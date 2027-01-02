"""#1344: a ``NativeCompositionHost`` (re)started during an in-process maintenance window.

The provider handshake (reports, then facade activation) never runs against an
open window or on reports read before one: that boot is refused typed before it
admits anything, its boot nonce is preserved for ``restart_deferred``, and the
worker restarts it once through the host's normal start path when the window
ends with the gate open. Recovery is keyed to the window's end and the deferred
boot's nonce, never to time. Temporary state only; external transport is denied.
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from src.db import engine as db_engine
from src.db.engine import get_session, set_state_gate, state_gate
from src.db.models import AuditEvent, Goal
from src.runtime_plugins import worker as worker_module
from src.runtime_plugins.bridge import (
    PROVIDER_HANDSHAKE_DEFERRED,
    HostBlocked,
    ProviderHandshakeDeferred,
    cordis_recovery,
)
from src.runtime_plugins.native_host import NativeCompositionHost, NativeHostState
from src.runtime_plugins.ownership import CompositionDependency
from src.runtime_plugins.worker import (
    ProviderWorker,
    StateMaintenanceRefused,
    attach,
    domain_provider_unavailable,
)
from tests.support.native_runtime import cutover_native_domain, deny_sockets
from tests.test_provider_facades_1024 import _FakeHost


@pytest.fixture(autouse=True)
def _detached_worker():
    set_state_gate(None)
    worker_module._set_current(None)
    yield
    set_state_gate(None)
    worker_module._set_current(None)


class _RecordingHost(_FakeHost):
    """A fake boot that records the worker's one restart call."""

    def __init__(self, nonce):
        super().__init__(nonce=nonce)
        self.restarts = []

    async def restart_deferred(self, boot_nonce, *, may_start=None):
        self.restarts.append(boot_nonce)
        return False


async def _maintenance_events(db):
    async with db() as session:
        return (
            await session.execute(
                select(func.count()).select_from(AuditEvent).where(
                    AuditEvent.event_type == worker_module.MAINTENANCE_EVENT
                )
            )
        ).scalar_one()


# ------------------------------------------------------------------ worker (no host start)


@pytest.mark.asyncio
async def test_a_handshake_during_a_window_is_refused_typed_and_restarted_once_when_it_ends(db):
    worker = attach(ProviderWorker())
    await worker.activate()
    reporting, activating = _RecordingHost("1" * 64), _RecordingHost("2" * 64)
    async with worker.maintenance("backup"):
        with pytest.raises(ProviderHandshakeDeferred) as deferred:
            await worker.current_reports(reporting)
        assert deferred.value.args[0] == PROVIDER_HANDSHAKE_DEFERRED
        with pytest.raises(ProviderHandshakeDeferred):
            await worker.activate_facades(activating)
        assert activating.requests == [], "a refused activation asks no facade anything"
        assert dict(worker._deferred_hosts) == {reporting: "1" * 64, activating: "2" * 64}
        assert reporting.restarts == activating.restarts == [], "nothing restarts while the window is open"
    assert state_gate() == ("active", None)
    await worker._handshake_recovery
    # Exactly one restart per deferred boot, keyed to its nonce; a refused restart is not retried.
    assert reporting.restarts == ["1" * 64] and activating.restarts == ["2" * 64]
    assert dict(worker._deferred_hosts) == {}
    assert await _maintenance_events(db) == 1


@pytest.mark.asyncio
async def test_a_failed_resume_never_restarts_a_deferred_boot(db, monkeypatch):
    worker = attach(ProviderWorker())
    await worker.activate()
    host = _RecordingHost("3" * 64)

    async def audit_gone():
        raise worker_module.ProviderActivationError("audit", "audit_write_unavailable")

    async with worker.maintenance("backup"):
        with pytest.raises(ProviderHandshakeDeferred):
            await worker.current_reports(host)
        monkeypatch.setitem(worker_module._PREDICATES, "audit", audit_gone)
    assert state_gate() == ("failed", "audit_write_unavailable")
    assert worker._handshake_recovery is None and host.restarts == []
    assert dict(worker._deferred_hosts) == {host: "3" * 64}, "the boot stays deferred and typed"


@pytest.mark.asyncio
async def test_a_shutdown_never_restarts_a_deferred_boot_and_refuses_new_handshakes(db):
    second = attach(ProviderWorker())
    await second.activate()
    other = _RecordingHost("4" * 64)
    async with second.maintenance("backup"):
        with pytest.raises(ProviderHandshakeDeferred):
            await second.current_reports(other)
        second.begin_shutdown()
    assert second._handshake_recovery is None and other.restarts == []
    # A shutting-down worker refuses a handshake outright (no deferral, no restart).
    with pytest.raises(worker_module.ProviderActivationError, match="state_provider_deactivating"):
        await second.current_reports(other)


@pytest.mark.asyncio
async def test_restart_deferred_only_touches_the_boot_that_was_deferred():
    host = NativeCompositionHost()
    assert await host.restart_deferred(None) is False
    assert await host.restart_deferred("5" * 64) is False
    assert host.state == NativeHostState.STOPPED.value and not host.admitting
    host.state, host.reason, host.boot_nonce = NativeHostState.STOPPED.value, None, "5" * 64
    assert await host.restart_deferred("5" * 64) is False and host.boot_nonce == "5" * 64
    host.state, host.reason, host.boot_nonce = NativeHostState.READY.value, None, "5" * 64
    assert await host.restart_deferred("5" * 64) is False and host.boot_nonce == "5" * 64
    host.state, host.reason, host.boot_nonce = NativeHostState.BLOCKED.value, "native_provider_reports_failed", "5" * 64
    assert await host.restart_deferred("5" * 64) is False and not host.admitting
    host.reason = PROVIDER_HANDSHAKE_DEFERRED
    assert await host.restart_deferred("6" * 64) is False and not host.admitting, "another boot's nonce"
    # The deferred boot ran with both provider sources: a teardown that cleared them, or an
    # owner predicate that no longer holds, refuses the restart under the lifecycle lock.
    host._boot_sources = (True, True)
    assert await host.restart_deferred("5" * 64) is False and not host.admitting, "sources cleared"

    async def source(_host):
        raise AssertionError("never called")

    host.provider_reports_source = host.facade_activation_source = source
    asked = []

    def shutting_down():
        asked.append(host._lifecycle_lock.locked())
        return False

    assert await host.restart_deferred("5" * 64, may_start=shutting_down) is False and not host.admitting
    assert asked == [True], "the owner's predicate is read under the lifecycle lock"
    assert (host.state, host.reason) == (NativeHostState.BLOCKED.value, PROVIDER_HANDSHAKE_DEFERRED)
    snapshot = host.snapshot()
    assert snapshot["reason"] == PROVIDER_HANDSHAKE_DEFERRED
    assert "maintenance step" in cordis_recovery("blocked", PROVIDER_HANDSHAKE_DEFERRED)


# ------------------------------------------------------------------ native host


@pytest.fixture
async def maintained_host(db, monkeypatch):
    deny_sockets(monkeypatch)
    worker = attach(ProviderWorker())
    await worker.activate()
    host = NativeCompositionHost()
    sent: list[tuple[str | None, str]] = []
    original_activate = host.activate_facade

    async def observe_activate(request):
        sent.append((host.boot_nonce, "provider.activate"))
        return await original_activate(request)

    host.activate_facade = observe_activate

    async def observed_reports(target):
        reports = await worker.current_reports(target)
        for _ in reports:
            sent.append((target.boot_nonce, "provider.readiness"))
        return reports

    try:
        snapshot = await host.start()
        assert host.admitting, snapshot
        await cutover_native_domain(host, "seraph.memory.v1", to="native")
        host.provider_reports_source = observed_reports
        host.facade_activation_source = worker.activate_facades
        assert [item["state"] for item in await worker.activate_facades(host)] == ["active"]
        yield worker, host, sent
    finally:
        await host.stop()
        assert host.snapshot()["cleanup"]["process_reaped"] is True


def _memory_dependency(worker):
    row = worker._facade_rows["memory"]
    return (CompositionDependency("seraph.memory.v1", row[0], row[1], row[2]),)


@pytest.mark.asyncio
async def test_a_host_restarted_during_maintenance_admits_again_after_resume(db, maintained_host):
    worker, host, sent = maintained_host
    first_boot = host.boot_nonce
    async with worker.maintenance("backup"):
        await host.stop()
        await host.start()
        assert host.admitting is False
        deferred_boot = host.boot_nonce
        assert deferred_boot is not None and deferred_boot != first_boot
        assert (host.state, host.reason, host.admitting) == ("blocked", PROVIDER_HANDSHAKE_DEFERRED, False)
        with pytest.raises(HostBlocked):
            await host.request_service("goals.read", {}, original_scope=None)
        # Refused before anything was reported, activated, or admitted for that boot.
        assert [method for boot, method in sent if boot == deferred_boot] == []
        assert dict(worker._deferred_hosts) == {host: deferred_boot}
    assert state_gate() == ("active", None)
    await worker._handshake_recovery
    # The window's end restarted it once, through the normal start path.
    assert host.admitting and host.boot_nonce not in {first_boot, deferred_boot}
    assert host.snapshot()["state"] == "ready"
    fresh = [method for boot, method in sent if boot == host.boot_nonce]
    assert fresh.count("provider.readiness") == len(host._provider_reports) == 7, "fresh reports for the new boot"
    assert fresh.count("provider.activate") == 1, "one facade activation, never replayed"
    assert worker._facades["memory"]["boot_nonce"] == host.boot_nonce
    assert worker.status["memory"].state == "active"
    vector = _memory_dependency(worker)
    assert domain_provider_unavailable("seraph.memory.v1", vector=vector, boot_nonce=host.boot_nonce) is None
    for stale in (first_boot, deferred_boot):
        assert (
            domain_provider_unavailable("seraph.memory.v1", vector=vector, boot_nonce=stale)
            == "native_provider_memory_facade_inactive"
        )
    assert dict(worker._deferred_hosts) == {} and await _maintenance_events(db) == 1


@pytest.mark.asyncio
async def test_reports_read_before_a_window_never_activate_a_facade(db, maintained_host):
    worker, host, sent = maintained_host
    windows = []

    async def reports_then_window(target):
        reports = await worker.current_reports(target)
        for _ in reports:
            sent.append((target.boot_nonce, "provider.readiness"))
        if not windows:
            # A whole window opens and ends between this boot's reports and its activation.
            windows.append(target.boot_nonce)
            async with worker.maintenance("backup"):
                pass
        return reports

    host.provider_reports_source = reports_then_window
    await host.stop()
    await host.start()
    assert host.admitting is False
    stale_boot = host.boot_nonce
    assert stale_boot is not None
    assert (host.state, host.reason) == ("blocked", PROVIDER_HANDSHAKE_DEFERRED) and windows == [stale_boot]
    assert "provider.activate" not in [method for boot, method in sent if boot == stale_boot]
    # The window already ended, so its end (not a timer) restarts the boot now.
    await worker._handshake_recovery
    assert host.admitting and host.boot_nonce != stale_boot
    fresh = [method for boot, method in sent if boot == host.boot_nonce]
    assert fresh.count("provider.readiness") == 7 and fresh.count("provider.activate") == 1
    assert worker._facades["memory"]["boot_nonce"] == host.boot_nonce
    assert dict(worker._deferred_hosts) == {} and await _maintenance_events(db) == 1


# ------------------------------------------------------------------ windows that end without a copy


async def _draining_window(worker, monkeypatch):
    """A window held in its drain by one open session; returns (task, release)."""
    held, release, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_drain = db_engine.drain_open_sessions

    async def observed_drain(wake=None):
        draining.set()
        await original_drain(wake)

    monkeypatch.setattr(db_engine, "drain_open_sessions", observed_drain)

    async def holder():
        async with get_session() as session:
            await session.execute(select(Goal.id).limit(1))
            held.set()
            await release.wait()

    async def maintain():
        async with worker.maintenance("backup"):
            raise AssertionError("an aborted drain never copies")

    holding = asyncio.create_task(holder())
    await held.wait()
    maintaining = asyncio.create_task(maintain())
    await draining.wait()
    return holding, maintaining, release


@pytest.mark.asyncio
async def test_an_abort_while_draining_restarts_the_deferred_boot(db, monkeypatch):
    worker = attach(ProviderWorker())
    await worker.activate()
    host = _RecordingHost("7" * 64)
    holding, maintaining, release = await _draining_window(worker, monkeypatch)
    with pytest.raises(ProviderHandshakeDeferred):
        await worker.current_reports(host)
    assert worker.abort_maintenance() is True
    with pytest.raises(StateMaintenanceRefused, match="state_maintenance_aborted"):
        await maintaining
    release.set()
    await holding
    assert state_gate() == ("active", None)
    await worker._handshake_recovery
    assert host.restarts == ["7" * 64] and dict(worker._deferred_hosts) == {}


@pytest.mark.asyncio
async def test_a_shutdown_abort_while_draining_never_restarts_the_deferred_boot(db, monkeypatch):
    worker = attach(ProviderWorker())
    await worker.activate()
    host = _RecordingHost("8" * 64)
    holding, maintaining, release = await _draining_window(worker, monkeypatch)
    with pytest.raises(ProviderHandshakeDeferred):
        await worker.current_reports(host)
    worker.begin_shutdown()
    with pytest.raises(StateMaintenanceRefused, match="state_maintenance_shutdown"):
        await maintaining
    release.set()
    await holding
    assert worker._handshake_recovery is None and host.restarts == []


@pytest.mark.asyncio
async def test_a_window_that_failed_between_reports_and_activation_never_restarts(db, monkeypatch):
    worker = attach(ProviderWorker())
    await worker.activate()
    host = _RecordingHost("9" * 64)
    await worker.current_reports(host)

    async def audit_gone():
        raise worker_module.ProviderActivationError("audit", "audit_write_unavailable")

    async with worker.maintenance("backup"):
        monkeypatch.setitem(worker_module._PREDICATES, "audit", audit_gone)
    assert state_gate() == ("failed", "audit_write_unavailable")
    with pytest.raises(ProviderHandshakeDeferred):
        await worker.activate_facades(host)
    assert host.requests == [] and worker._handshake_recovery is None and host.restarts == []
    assert dict(worker._deferred_hosts) == {host: "9" * 64}, "blocked and typed, as after a failed resume"


@pytest.mark.asyncio
async def test_reports_left_by_an_earlier_boot_never_defer_a_later_one(db):
    worker = attach(ProviderWorker())
    await worker.activate()
    host = _RecordingHost("a" * 64)
    await worker.current_reports(host)
    async with worker.maintenance("backup"):
        pass
    # That boot failed before its activation; a later boot of the same host activates directly.
    host.boot_nonce = "b" * 64
    assert await worker.activate_facades(host) == []
    assert host.restarts == [] and dict(worker._deferred_hosts) == {}


@pytest.mark.asyncio
async def test_a_teardown_while_the_restart_waits_never_admits_a_boot_without_its_handshake(db, maintained_host):
    """The restart waits on the lifecycle lock while the deferred boot finishes; app teardown
    runs meanwhile (begin_shutdown, sources cleared, stop queued)."""
    worker, host, sent = maintained_host
    windows, entered, stopping = [], asyncio.Event(), []

    async def reports_then_window(target):
        reports = await worker.current_reports(target)
        for _ in reports:
            sent.append((target.boot_nonce, "provider.readiness"))
        if not windows:
            windows.append(target.boot_nonce)
            async with worker.maintenance("backup"):
                pass
        return reports

    original_restart = host.restart_deferred

    async def observed_restart(boot_nonce, **kwargs):
        entered.set()  # the recovery is now queued on the lifecycle lock, ahead of stop()
        return await original_restart(boot_nonce, **kwargs)

    host.restart_deferred = observed_restart
    await host.stop()
    host.provider_reports_source = reports_then_window
    original_activate = host.facade_activation_source

    async def activate_then_teardown(target):
        try:
            return await original_activate(target)
        except ProviderHandshakeDeferred:
            if not stopping:
                await entered.wait()
                worker.begin_shutdown()
                host.provider_reports_source = None
                host.facade_activation_source = None
                stopping.append(asyncio.create_task(host.stop()))
            raise

    host.facade_activation_source = activate_then_teardown
    before = len(sent)
    await host.start()
    assert host.admitting is False
    deferred_boot = host.boot_nonce
    assert deferred_boot is not None
    assert host.reason == PROVIDER_HANDSHAKE_DEFERRED and len(stopping) == 1
    await worker._handshake_recovery
    await stopping[0]
    assert not host.admitting
    assert host.boot_nonce is None
    assert host.state == NativeHostState.STOPPED.value
    assert host.snapshot()["cleanup"]["process_reaped"] is True
    assert windows == [deferred_boot]
    assert [(boot, method) for boot, method in sent[before:]] == [
        (deferred_boot, "provider.readiness")
    ] * 7, "only the deferred boot ever spoke: no later boot admitted"

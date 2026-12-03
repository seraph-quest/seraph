"""#1344: a Cordis child (re)started during an in-process maintenance window.

The provider handshake (reports, then facade activation) never runs against an
open window or on reports read before one: that boot is refused typed before it
admits anything, its child stops, and the worker restarts it once, through the
host's normal start path, when the window ends with the gate open. Recovery is
keyed to the window's end and the deferred boot's nonce, never to time.
Temporary state only; external transport is denied.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import func, select

from src.db.engine import set_state_gate, state_gate
from src.db.models import AuditEvent
from src.runtime_plugins import worker as worker_module
from src.runtime_plugins.bridge import (PROVIDER_HANDSHAKE_DEFERRED, CordisHost, HostBlocked,
                                        ProviderHandshakeDeferred, cordis_recovery)
from src.runtime_plugins.ownership import CompositionDependency
from src.runtime_plugins.worker import ProviderWorker, attach, domain_provider_unavailable
from tests.test_cordis_services_core import NODE, _deny_external_transport, needs_host
from tests.test_provider_facades_1024 import _cut_memory_over, _FakeHost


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

    async def restart_deferred(self, boot_nonce):
        self.restarts.append(boot_nonce)
        return False


async def _maintenance_events(db):
    async with db() as session:
        return (await session.execute(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.event_type == worker_module.MAINTENANCE_EVENT))).scalar_one()


# ------------------------------------------------------------------ worker (no child)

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
        assert worker._deferred_hosts == {reporting: "1" * 64, activating: "2" * 64}
        assert reporting.restarts == activating.restarts == [], "nothing restarts while the window is open"
    assert state_gate() == ("active", None)
    await worker._handshake_recovery
    # Exactly one restart per deferred boot, keyed to its nonce; a refused restart is not retried.
    assert reporting.restarts == ["1" * 64] and activating.restarts == ["2" * 64]
    assert worker._deferred_hosts == {}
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
    assert worker._deferred_hosts == {host: "3" * 64}, "the boot stays deferred and typed"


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
    host = CordisHost(node_path=Path("/nonexistent/node"))
    assert await host.restart_deferred(None) is False
    assert await host.restart_deferred("5" * 64) is False
    assert host.state == "stopped" and host.process is None, "a host that was never deferred is not started"
    host.state, host.reason, host.boot_nonce, host._cleanup_state = "blocked", "child_failed", "5" * 64, "clean"
    assert await host.restart_deferred("5" * 64) is False and host.process is None
    host.reason = PROVIDER_HANDSHAKE_DEFERRED
    assert await host.restart_deferred("6" * 64) is False and host.process is None, "another boot's nonce"
    host._cleanup_state = "unknown"
    assert await host.restart_deferred("5" * 64) is False and host.process is None
    snapshot = host.snapshot()
    assert snapshot["reason"] == PROVIDER_HANDSHAKE_DEFERRED
    assert "maintenance step" in cordis_recovery("blocked", PROVIDER_HANDSHAKE_DEFERRED)


# ------------------------------------------------------------------ real child

@pytest.fixture
async def maintained_host(db, monkeypatch):
    _deny_external_transport(monkeypatch)
    worker = attach(ProviderWorker())
    await worker.activate()
    host = CordisHost(node_path=Path(NODE))
    sent = []
    original = host._rpc

    async def observe(method, **kwargs):
        sent.append((host.boot_nonce, method))
        return await original(method, **kwargs)
    host._rpc = observe
    try:
        assert await host.start(), host.snapshot()
        await _cut_memory_over(host)
        host.provider_reports_source = worker.current_reports
        host.facade_activation_source = worker.activate_facades
        assert [item["state"] for item in await worker.activate_facades(host)] == ["active"]
        yield worker, host, sent
    finally:
        await host.stop()
        assert host.snapshot()["cleanup"]["process_reaped"] is True


def _memory_dependency(worker):
    row = worker._facade_rows["memory"]
    return (CompositionDependency("seraph.memory.v1", row[0], row[1], row[2]),)


@needs_host
@pytest.mark.asyncio
async def test_a_child_restarted_during_maintenance_admits_again_after_resume(db, maintained_host):
    worker, host, sent = maintained_host
    first_boot = host.boot_nonce
    async with worker.maintenance("backup"):
        await host.stop()
        assert await host.start() is False
        deferred_boot = host.boot_nonce
        assert deferred_boot != first_boot
        assert (host.state, host.reason, host.admitting) == ("blocked", PROVIDER_HANDSHAKE_DEFERRED, False)
        assert host.snapshot()["cleanup"]["process_reaped"] is True, "the deferred boot's child stopped"
        with pytest.raises(HostBlocked):
            await host.request()
        # Refused before anything was reported, activated or admitted for that boot.
        assert [method for boot, method in sent if boot == deferred_boot] == ["bootstrap.hello"]
        assert worker._deferred_hosts == {host: deferred_boot}
    assert state_gate() == ("active", None)
    await worker._handshake_recovery
    # The window's end restarted it once, through the normal start path.
    assert host.admitting and host.boot_nonce not in {first_boot, deferred_boot}
    assert (await host.request())["state"] == "ready"
    fresh = [method for boot, method in sent if boot == host.boot_nonce]
    assert fresh.count("bootstrap.hello") == 1
    assert fresh.count("provider.readiness") == len(host._provider_reports) == 7, "fresh reports for the new boot"
    assert fresh.count("provider.activate") == 1, "one facade activation, never replayed"
    assert worker._facades["memory"]["boot_nonce"] == host.boot_nonce
    assert worker.status["memory"].state == "active"
    vector = _memory_dependency(worker)
    assert domain_provider_unavailable("seraph.memory.v1", vector=vector, boot_nonce=host.boot_nonce) is None
    for stale in (first_boot, deferred_boot):
        assert (domain_provider_unavailable("seraph.memory.v1", vector=vector, boot_nonce=stale)
                == "native_provider_memory_facade_inactive")
    assert worker._deferred_hosts == {} and await _maintenance_events(db) == 1


@needs_host
@pytest.mark.asyncio
async def test_reports_read_before_a_window_never_activate_a_facade(db, maintained_host):
    worker, host, sent = maintained_host
    windows = []

    async def reports_then_window(target):
        reports = await worker.current_reports(target)
        if not windows:
            # A whole window opens and ends between this boot's reports and its activation.
            windows.append(target.boot_nonce)
            async with worker.maintenance("backup"):
                pass
        return reports
    host.provider_reports_source = reports_then_window
    await host.stop()
    assert await host.start() is False
    stale_boot = host.boot_nonce
    assert (host.state, host.reason) == ("blocked", PROVIDER_HANDSHAKE_DEFERRED) and windows == [stale_boot]
    assert "provider.activate" not in [method for boot, method in sent if boot == stale_boot]
    # The window already ended, so its end (not a timer) restarts the boot now.
    await worker._handshake_recovery
    assert host.admitting and host.boot_nonce != stale_boot
    fresh = [method for boot, method in sent if boot == host.boot_nonce]
    assert fresh.count("provider.readiness") == 7 and fresh.count("provider.activate") == 1
    assert worker._facades["memory"]["boot_nonce"] == host.boot_nonce
    assert worker._deferred_hosts == {} and await _maintenance_events(db) == 1

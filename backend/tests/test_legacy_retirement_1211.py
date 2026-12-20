"""#1211 PR C: the remaining manifest entries (R1), the retirement that refuses or waits (R2), its forward-only
marker (R3) behind a verified backup taken before any owner moves, and the typed blocks that replace the legacy
in-process loops.

Real SQLite and the real in-process maintenance backup (``ProviderWorker.maintenance_backup``) under the
workspace owner lease; temporary state only.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import zipfile
from contextlib import closing
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text, update

from src.db.engine import LEGACY_RETIRED_SCHEMA, OPERATOR_PRINCIPAL_SCHEMA, get_session
from src.db.models import AuditEvent, RuntimeCompositionState
from src.runtime_plugins import cutover
from src.runtime_plugins.cutover import (LEGACY_LOOP_RETIRED_REASON, LEGACY_RETIRED_REASON, OPERATOR_EVENT,
                                         PROOF_GATED_DOMAINS, R1_DOMAINS, RETIREMENT_EVENT, cutover_manifest,
                                         current_legacy_retirement, legacy_retired, legacy_retirement_status,
                                         prepare_legacy_retirement, run_boot_cutover, run_legacy_retirement,
                                         transition_domain)
from src.runtime_plugins.ownership import (DOMAINS, CompositionBindingError, composition_writer, inventory,
                                           legacy_composition_digest)
from src.runtime_plugins.trust import PIN_REFUSED_REASON, is_pinned_domain
from src.runtime_plugins.worker import ProviderWorker, attach
from src.runtime_plugins import worker as worker_module
from src.workspace.lifecycle import lifecycle_fence_marker
from tests.test_provider_facades_1024 import _detached_worker, workspace_db  # noqa: F401

pytestmark = pytest.mark.asyncio
INFERENCE = "seraph.inference.v1"
STOPPED = SimpleNamespace(admitting=False)
RUNNING = SimpleNamespace(admitting=True)
LOOP_DOMAINS = ("seraph.agent-loop.v1", "seraph.guardian.v1", "seraph.board-workers.v1")


@pytest.fixture(autouse=True)
def _fresh_retirement_status():
    cutover._set_retirement("pending")
    yield
    cutover._set_retirement("pending")


@pytest.fixture
async def leased(workspace_db):  # noqa: F811
    """A worker that holds the workspace owner lease, as the managed entry's worker does."""
    root, _database = workspace_db
    worker = attach(ProviderWorker(hold_workspace_lock=True, workspace_dir=str(root)))
    worker.acquire_workspace()
    await worker.activate()
    try:
        yield root, worker
    finally:
        worker.close_gate()
        await worker.close_state()
        worker.release_workspace()
        worker.detach()


async def _user_version() -> int:
    async with get_session() as db:
        return (await db.execute(text("PRAGMA user_version"))).scalar_one()


async def _events(event_type: str) -> list[dict]:
    async with get_session() as db:
        return [json.loads(raw) for raw in (await db.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == event_type))).scalars()]


async def _move_all(target: str, domains=None) -> None:
    """The fenced forward sequence for each manifest domain (Cordis without a running tree: blocked)."""
    for domain in domains or [entry.domain for entry in cutover_manifest()]:
        with lifecycle_fence_marker():
            async with get_session() as db:
                async with composition_writer(db):
                    await cutover._move(db, domain, target, None)


async def _mark(domain: str) -> None:
    """An operator transition's marker: with a legacy row, that domain counts as rolled back."""
    async with get_session() as db:
        db.add(AuditEvent(session_id=None, actor="operator:test", event_type=OPERATOR_EVENT, summary="rollback",
                          details_json=json.dumps({"runtime_domain": domain, "target": "legacy"})))


async def _retire(worker, host=RUNNING) -> dict:
    return await run_legacy_retirement(await prepare_legacy_retirement(worker.maintenance_backup, host),
                                       cutover_ran=True)


def _counting(worker):
    calls = []

    async def backup():
        calls.append(1)
        return await worker.maintenance_backup()
    return backup, calls


# ------------------------------------------------------------------------- R1

async def test_every_transferable_domain_is_in_the_manifest_and_inference_is_pinned():
    manifest = {entry.domain for entry in cutover_manifest()}
    assert set(R1_DOMAINS) == {"seraph.goals.v1", "seraph.memory.v1", "seraph.artifacts.v1", "seraph.capabilities.v1",
                               "seraph.research.v1", "seraph.source-extraction.v1", "seraph.conversation.v1",
                               "seraph.connections.v1"}
    assert set(R1_DOMAINS) <= manifest and set(R1_DOMAINS) <= PROOF_GATED_DOMAINS
    # Every domain is either transferable through the manifest or pinned to the Python owner: none is neither.
    assert {domain for domain in DOMAINS if domain not in manifest and not is_pinned_domain(domain)} == set()
    assert is_pinned_domain(INFERENCE) and INFERENCE not in manifest
    with pytest.raises(CompositionBindingError) as refused:
        cutover.register_cutover_domain(INFERENCE)
    assert refused.value.reason_code == PIN_REFUSED_REASON


async def test_without_this_boots_proof_the_r1_domains_keep_their_legacy_owner_ready(workspace_db):  # noqa: F811
    from src.runtime_plugins.bridge import CordisHost
    receipts = {item["runtime_domain"]: item for item in await run_boot_cutover(CordisHost())}
    assert all(receipts[domain] == {"runtime_domain": domain, "action": "deferred",
                                    "reason": "cordis_boot_proof_missing"} for domain in R1_DOMAINS)
    async with get_session() as db:
        rows = await inventory(db)
    assert all((rows[domain].owner_kind, rows[domain].epoch, rows[domain].state) == ("legacy", 1, "ready")
               for domain in (*R1_DOMAINS, INFERENCE))


# ------------------------------------------------------------------------- R2 / R3

async def test_the_retirement_backs_up_first_then_writes_its_forward_only_marker(leased):
    root, worker = leased
    await _move_all("cordis")
    assert await _user_version() < LEGACY_RETIRED_SCHEMA
    status = await _retire(worker)
    assert status["state"] == "retired" and status["reason"] is None
    archive = Path(status["backup_path"])
    assert archive.is_file()
    assert await _user_version() == LEGACY_RETIRED_SCHEMA > OPERATOR_PRINCIPAL_SCHEMA
    # The backup is the workspace before the marker: an older release can restore it.
    with zipfile.ZipFile(archive) as packed:
        name = next(item for item in packed.namelist() if item.endswith("/seraph.db"))
        copy = root.parent / "pre-retirement.db"
        copy.write_bytes(packed.read(name))
    with closing(sqlite3.connect(copy)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] < LEGACY_RETIRED_SCHEMA
    events = await _events(RETIREMENT_EVENT)
    assert len(events) == 1 and events[0]["backup_path"] == str(archive)
    assert events[0]["schema"] == LEGACY_RETIRED_SCHEMA and events[0]["backup_manifest_sha256"]
    assert events[0]["owners"][INFERENCE]["owner_kind"] == "legacy"
    assert legacy_retirement_status() == status
    # Once per workspace: a later start reads the marker and takes no second backup.
    cutover._set_retirement("pending")
    backup, calls = _counting(worker)
    again = await run_legacy_retirement(await prepare_legacy_retirement(backup, RUNNING), cutover_ran=True)
    assert again == {"state": "retired", "reason": None, "domains": [], "backup_path": str(archive),
                     "unknown_path": None}
    assert calls == [] and len(await _events(RETIREMENT_EVENT)) == 1


async def test_the_backup_is_taken_before_this_starts_cutover_moves_any_owner(leased):
    """The design promise: the pre-retirement backup holds the owners as the start found them."""
    root, worker = leased
    await _move_all("cordis", [entry.domain for entry in cutover_manifest() if entry.domain not in R1_DOMAINS])
    prepared = await prepare_legacy_retirement(worker.maintenance_backup, RUNNING)
    assert prepared["state"] == "ready"
    # This start's cutover moves the R1 domains only now, after the archive was written.
    await _move_all("cordis", R1_DOMAINS)
    status = await run_legacy_retirement(prepared, cutover_ran=True)
    assert status["state"] == "retired"
    with zipfile.ZipFile(status["backup_path"]) as packed:
        name = next(item for item in packed.namelist() if item.endswith("/seraph.db"))
        copy = root.parent / "found.db"
        copy.write_bytes(packed.read(name))
    with closing(sqlite3.connect(copy)) as connection:
        owners = dict(connection.execute("SELECT runtime_domain, owner_kind FROM runtime_composition_states"))
    assert all(owners[domain] == "legacy" for domain in R1_DOMAINS)


async def test_legacy_domains_make_the_retirement_wait_and_no_backup_piles_up(leased):
    root, worker = leased
    # No running tree and every domain still legacy: it waits without taking a backup.
    backup, calls = _counting(worker)
    waiting = await run_legacy_retirement(await prepare_legacy_retirement(backup, STOPPED), cutover_ran=True)
    assert (waiting["state"], waiting["reason"]) == ("waiting", "legacy_retirement_domains_not_cut_over")
    assert set(R1_DOMAINS) <= set(waiting["domains"]) and calls == []
    # A running tree that still did not prove them: the backup is taken, then removed as unused.
    prepared = await prepare_legacy_retirement(worker.maintenance_backup, RUNNING)
    archive = Path(prepared["receipt"]["archive_path"])
    assert archive.is_file()
    again = await run_legacy_retirement(prepared, cutover_ran=True)
    assert again["state"] == "waiting" and not archive.exists()
    assert not await legacy_retired() and await _events(RETIREMENT_EVENT) == []


async def test_a_cutover_step_that_raised_never_retires(leased):
    _root, worker = leased
    await _move_all("cordis")
    prepared = await prepare_legacy_retirement(worker.maintenance_backup, RUNNING)
    archive = Path(prepared["receipt"]["archive_path"])
    status = await run_legacy_retirement(prepared, cutover_ran=False)
    assert (status["state"], status["reason"]) == ("waiting", "legacy_retirement_cutover_failed")
    assert not archive.exists() and not await legacy_retired()


async def test_a_failed_backup_refuses_the_one_way_step(leased, monkeypatch):
    _root, worker = leased
    await _move_all("cordis")
    from src.workspace import lifecycle

    def failing_backup(root, *, registry):
        raise lifecycle.WorkspaceLifecycleError("disk full")
    monkeypatch.setattr(lifecycle, "backup_workspace", failing_backup)
    before = await _user_version()
    status = await _retire(worker)
    assert (status["state"], status["reason"], status["backup_path"]) == (
        "backup_failed", "state_maintenance_backup_failed", None)
    assert await _user_version() == before and await _events(RETIREMENT_EVENT) == []
    assert not await legacy_retired()


async def test_an_undeclared_workspace_entry_refuses_the_backup_and_is_named(leased):
    """An agent may write an undeclared file (state_registry ``agent_workspace_access``); the backup refuses it."""
    root, worker = leased
    await _move_all("cordis")
    stray = Path(root) / "agent-notes"
    stray.mkdir(mode=0o700)
    (stray / "draft.txt").write_text("written by an agent file tool")
    before = await _user_version()
    status = await _retire(worker)
    assert (status["state"], status["reason"], status["unknown_path"], status["backup_path"]) == (
        "backup_failed", "state_maintenance_backup_unknown_workspace_path", "agent-notes", None)
    assert await _user_version() == before and await _events(RETIREMENT_EVENT) == []
    assert not await legacy_retired()
    # Once the entry is gone, the next start retires as usual.
    (stray / "draft.txt").unlink()
    stray.rmdir()
    status = await _retire(worker)
    assert (status["state"], status["unknown_path"]) == ("retired", None)


async def test_a_backup_that_left_no_archive_refuses_too(leased):
    await _move_all("cordis")

    async def phantom_backup():
        return {"status": "created", "archive_path": "/nonexistent/seraph-backup.zip"}
    status = await run_legacy_retirement(await prepare_legacy_retirement(phantom_backup, RUNNING), cutover_ran=True)
    assert (status["state"], status["reason"]) == ("backup_failed", "legacy_retirement_backup_unverified")
    assert not await legacy_retired() and await _events(RETIREMENT_EVENT) == []


async def test_a_resume_that_fails_after_the_backup_says_restart(leased, monkeypatch):
    """The archive step ran but the state provider did not reopen: every session fails until a restart."""
    from src.db.engine import state_gate
    _root, worker = leased
    await _move_all("cordis")

    async def broken_tasks():
        raise RuntimeError("unexpected")
    monkeypatch.setitem(worker_module._PREDICATES, "tasks", broken_tasks)
    prepared = await prepare_legacy_retirement(worker.maintenance_backup, RUNNING)
    assert prepared == {"state": "backup_failed", "reason": "state_maintenance_resume_failed"}
    assert state_gate() == ("failed", "state_maintenance_resume_failed")
    status = await run_legacy_retirement(prepared, cutover_ran=True)
    assert (status["state"], status["reason"]) == ("backup_failed", "state_maintenance_resume_failed")


async def test_a_rolled_back_domain_refuses_the_retirement_but_seraph_still_runs_it(leased):
    _root, worker = leased
    await _move_all("cordis", [entry.domain for entry in cutover_manifest() if entry.domain != "seraph.guardian.v1"])
    await _mark("seraph.guardian.v1")
    backup, calls = _counting(worker)
    status = await run_legacy_retirement(await prepare_legacy_retirement(backup, RUNNING), cutover_ran=True)
    assert status == {"state": "refused", "reason": "legacy_retirement_domains_rolled_back",
                      "domains": ["seraph.guardian.v1"], "backup_path": None, "unknown_path": None}
    # No backup, no marker: this install keeps its legacy path and the next start tries again.
    assert calls == [] and not await legacy_retired() and await _events(RETIREMENT_EVENT) == []
    from src.runtime_plugins.guardian_turns import guardian_runtime_status
    assert (await guardian_runtime_status())["loop"] == "legacy.guardian"


async def test_a_rollback_between_the_backup_and_the_marker_is_seen_in_the_writer(leased, tmp_path):
    await _move_all("cordis")
    archive = tmp_path / "pre-retirement.zip"

    async def backup_then_rollback():
        archive.write_bytes(b"archive")
        # An operator rollback lands after the backup, before the retirement's writer.
        await _move_all("legacy", ["seraph.browser.v1"])
        await _mark("seraph.browser.v1")
        return {"status": "created", "archive_path": str(archive), "archive_manifest_sha256": "f" * 64}
    prepared = await prepare_legacy_retirement(backup_then_rollback, RUNNING)
    assert prepared["state"] == "ready"
    status = await run_legacy_retirement(prepared, cutover_ran=True)
    assert (status["state"], status["domains"]) == ("refused", ["seraph.browser.v1"])
    assert not archive.exists() and not await legacy_retired()


async def test_without_the_owner_lease_the_retirement_waits(workspace_db):  # noqa: F811
    async def never():
        raise AssertionError("no backup without the lease")
    status = await run_legacy_retirement(await prepare_legacy_retirement(never, RUNNING), cutover_ran=True)
    assert (status["state"], status["reason"]) == ("deferred", "composition_owner_lease_missing")
    assert not await legacy_retired()


# ------------------------------------------------------------------------- after the retirement

async def test_after_the_retirement_legacy_is_no_target_and_each_legacy_loop_is_a_typed_block(leased, monkeypatch):
    _root, worker = leased
    await _move_all("cordis")
    assert (await _retire(worker))["state"] == "retired"
    from src.runtime_plugins.bridge import CordisHost
    for domain in ("seraph.agent-loop.v1", "seraph.browser.v1", "seraph.goals.v1"):
        with pytest.raises(CompositionBindingError) as refused:
            await transition_domain(domain, "legacy", host=CordisHost(), actor="operator:test")
        assert refused.value.reason_code == LEGACY_RETIRED_REASON
    # The writer checks the marker again itself, whatever the early read said.
    async def stale() -> bool:
        return False
    real = cutover.legacy_retired
    cutover.legacy_retired = stale
    try:
        with pytest.raises(CompositionBindingError) as refused:
            await transition_domain("seraph.browser.v1", "legacy", host=CordisHost(), actor="operator:test")
    finally:
        cutover.legacy_retired = real
    assert refused.value.reason_code == LEGACY_RETIRED_REASON
    # A loop owner row that is somehow legacy after the retirement (e.g. edited by hand) runs no in-process loop.
    async with get_session() as db:
        for domain in LOOP_DOMAINS:
            await db.execute(update(RuntimeCompositionState).where(RuntimeCompositionState.runtime_domain == domain)
                             .values(owner_kind="legacy", composition_digest=legacy_composition_digest(domain),
                                     state="ready"))
    from src.runtime_plugins.agent_turns import chat_route, chat_runtime_status
    from src.runtime_plugins.board_worker_turns import board_worker_runtime_status
    from src.runtime_plugins.guardian_turns import guardian_runtime_status
    for status in (await chat_runtime_status(CordisHost()), await guardian_runtime_status(CordisHost()),
                   await board_worker_runtime_status(CordisHost())):
        assert (status["loop"], status["reason"]) == ("blocked", LEGACY_LOOP_RETIRED_REASON)
        assert "pre-retirement backup" in status["recovery"]
    assert chat_route(await chat_runtime_status(CordisHost())) == "blocked"


async def test_after_the_retirement_an_empty_inventory_is_a_typed_block_for_each_loop(leased):
    """#1026: an emptied inventory (or, for guardian and board workers, no inventory table) is no way back to the
    legacy in-process loops once the workspace recorded the retirement."""
    _root, worker = leased
    await _move_all("cordis")
    assert (await _retire(worker))["state"] == "retired"
    from src.runtime_plugins.agent_turns import chat_route, chat_runtime_status, enter_chat_route
    from src.runtime_plugins.board_worker_turns import board_worker_runtime_status
    from src.runtime_plugins.bridge import CordisHost
    from src.runtime_plugins.cutover import legacy_turns
    from src.runtime_plugins.guardian_turns import guardian_runtime_status
    async with get_session() as db:
        await db.execute(RuntimeCompositionState.__table__.delete())
    async with get_session() as db:
        assert await inventory(db) == {}
    statuses = (await chat_runtime_status(CordisHost()), await guardian_runtime_status(CordisHost()),
                await board_worker_runtime_status(CordisHost()))
    for status in statuses:
        assert (status["loop"], status["reason"], status["owner_epoch"]) == ("blocked", LEGACY_LOOP_RETIRED_REASON,
                                                                             None)
        assert "pre-retirement backup" in status["recovery"]
    assert statuses[0]["route"] == "chat_agent" and statuses[0]["owner_kind"] is None
    assert chat_route(statuses[0]) == "blocked"
    # Chat admission routes it blocked and holds no legacy drain gate for it.
    status, route, legacy_gate_held = await enter_chat_route()
    assert (route, legacy_gate_held, status["reason"]) == ("blocked", False, LEGACY_LOOP_RETIRED_REASON)
    assert all(legacy_turns.active.get(domain, 0) == 0 for domain in LOOP_DOMAINS)
    # A database without the inventory table at all: guardian and board workers read it as never cut over,
    # which after the retirement is the same typed block.
    async with get_session() as db:
        await db.execute(text("DROP TABLE runtime_composition_states"))
    for status in (await guardian_runtime_status(CordisHost()), await board_worker_runtime_status(CordisHost())):
        assert (status["loop"], status["reason"]) == ("blocked", LEGACY_LOOP_RETIRED_REASON)


async def test_before_the_retirement_an_empty_inventory_still_runs_the_legacy_loops(leased):
    """The pre-retirement reading of an unseeded inventory is unchanged (#1108 decides the legacy arms)."""
    from src.runtime_plugins import agent_turns, board_worker_turns, guardian_turns
    from src.runtime_plugins.bridge import CordisHost
    assert not await legacy_retired()
    async with get_session() as db:
        await db.execute(RuntimeCompositionState.__table__.delete())
    for module, status_of in ((agent_turns, agent_turns.chat_runtime_status),
                              (guardian_turns, guardian_turns.guardian_runtime_status),
                              (board_worker_turns, board_worker_turns.board_worker_runtime_status)):
        status = await status_of(CordisHost())
        assert (status["loop"], status["reason"]) == (module.LOOP_NAMES["legacy"], None)


async def test_a_boot_without_the_retirement_step_still_reports_it_retired(leased):
    """A management-only or lease-less process never runs the retirement; status reads the workspace."""
    _root, worker = leased
    await _move_all("cordis")
    retired = await _retire(worker)
    cutover._set_retirement("pending")
    assert await current_legacy_retirement() == retired
    cutover._set_retirement("deferred", reason="composition_owner_lease_missing")
    assert await current_legacy_retirement() == retired


async def test_the_api_refuses_a_legacy_target_before_any_drain(leased, monkeypatch):
    _root, worker = leased
    await _move_all("cordis")
    assert (await _retire(worker))["state"] == "retired"
    from fastapi import HTTPException
    from src.api import runtime_composition
    operator = SimpleNamespace(ownership_continuity="stable", principal=SimpleNamespace(principal_id="operator:root:x"))
    monkeypatch.setattr(runtime_composition, "_operator", lambda request: operator)
    body = runtime_composition.OwnerTransition(target="legacy", expected_epoch=1,
                                               confirm_domain="seraph.scheduler.v1")
    with pytest.raises(HTTPException) as refused:
        await runtime_composition.transition_domain_owner(SimpleNamespace(), "seraph.scheduler.v1", body)
    assert refused.value.status_code == 409
    assert refused.value.detail == {"code": LEGACY_RETIRED_REASON, "recovery_action": "restore_pre_retirement_backup"}
    listed = await runtime_composition.list_domains(SimpleNamespace())
    assert listed["legacy_retirement"]["state"] == "retired"


async def test_init_db_keeps_the_marker_and_refuses_a_newer_workspace(tmp_path):
    from sqlalchemy.ext.asyncio import create_async_engine
    from src.db.engine import _ensure_operator_principals
    path = tmp_path / "marker.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(f"PRAGMA user_version = {LEGACY_RETIRED_SCHEMA}")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.begin() as conn:
            await _ensure_operator_principals(conn)
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == LEGACY_RETIRED_SCHEMA
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(f"PRAGMA user_version = {LEGACY_RETIRED_SCHEMA + 1}")
        with pytest.raises(RuntimeError, match="requires a newer compatible runtime"):
            async with engine.begin() as conn:
                await _ensure_operator_principals(conn)
    finally:
        await engine.dispose()

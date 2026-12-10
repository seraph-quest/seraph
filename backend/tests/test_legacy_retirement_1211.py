"""#1211 PR C: the remaining manifest entries (R1), the retirement that refuses (R2), its forward-only
marker (R3) behind a verified backup, and the typed blocks that replace the legacy in-process loops.

Real SQLite and the real in-process maintenance backup (``ProviderWorker.maintenance_backup``) under the
workspace owner lease; temporary state only.
"""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import zipfile
from contextlib import closing

import pytest
from sqlalchemy import select, text

from src.db.engine import LEGACY_RETIRED_SCHEMA, OPERATOR_PRINCIPAL_SCHEMA, get_session
from src.db.models import AuditEvent
from src.runtime_plugins import cutover
from src.runtime_plugins.cutover import (LEGACY_LOOP_RETIRED_REASON, LEGACY_RETIRED_REASON, OPERATOR_EVENT,
                                         PROOF_GATED_DOMAINS, R1_DOMAINS, RETIREMENT_EVENT, cutover_manifest,
                                         legacy_retired, legacy_retirement_status, run_boot_cutover,
                                         run_legacy_retirement, transition_domain)
from src.runtime_plugins.ownership import DOMAINS, CompositionBindingError, inventory
from src.runtime_plugins.trust import PIN_REFUSED_REASON, is_pinned_domain
from src.runtime_plugins.worker import ProviderWorker, attach
from tests.test_provider_facades_1024 import _detached_worker, workspace_db  # noqa: F401

pytestmark = pytest.mark.asyncio
INFERENCE = "seraph.inference.v1"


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


async def _roll_back(domain: str) -> None:
    """What a sticky operator rollback leaves: a legacy-owned row whose domain carries an operator marker."""
    async with get_session() as db:
        assert (await inventory(db))[domain].owner_kind == "legacy"
        db.add(AuditEvent(session_id=None, actor="operator:test", event_type=OPERATOR_EVENT, summary="rollback",
                          details_json=json.dumps({"runtime_domain": domain, "target": "legacy"})))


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

async def test_the_retirement_takes_a_verified_backup_then_writes_its_forward_only_marker(leased):
    root, worker = leased
    assert await _user_version() < LEGACY_RETIRED_SCHEMA
    status = await run_legacy_retirement(worker.maintenance_backup)
    assert status["state"] == "retired" and status["reason"] is None
    archive = Path(status["backup_path"])
    assert archive.is_file()
    assert await _user_version() == LEGACY_RETIRED_SCHEMA > OPERATOR_PRINCIPAL_SCHEMA
    # The backup is the pre-retirement workspace: an older release can restore it.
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
    calls = []

    async def counting_backup():
        calls.append(1)
        return await worker.maintenance_backup()
    again = await run_legacy_retirement(counting_backup)
    assert again == {"state": "retired", "reason": None, "domains": [], "backup_path": str(archive)}
    assert calls == [] and len(await _events(RETIREMENT_EVENT)) == 1


async def test_a_failed_backup_refuses_the_one_way_step(leased, monkeypatch):
    _root, worker = leased
    from src.workspace import lifecycle

    def failing_backup(root, *, registry):
        raise lifecycle.WorkspaceLifecycleError("disk full")
    monkeypatch.setattr(lifecycle, "backup_workspace", failing_backup)
    before = await _user_version()
    status = await run_legacy_retirement(worker.maintenance_backup)
    assert (status["state"], status["reason"], status["backup_path"]) == (
        "backup_failed", "state_maintenance_backup_failed", None)
    assert await _user_version() == before and await _events(RETIREMENT_EVENT) == []
    assert not await legacy_retired()


async def test_a_backup_that_left_no_archive_refuses_too(leased):
    _root, worker = leased

    async def phantom_backup():
        return {"status": "created", "archive_path": "/nonexistent/seraph-backup.zip"}
    status = await run_legacy_retirement(phantom_backup)
    assert (status["state"], status["reason"]) == ("backup_failed", "legacy_retirement_backup_unverified")
    assert not await legacy_retired() and await _events(RETIREMENT_EVENT) == []


async def test_a_rolled_back_domain_refuses_the_retirement_but_seraph_still_runs_it(leased):
    _root, worker = leased
    await _roll_back("seraph.guardian.v1")
    calls = []

    async def backup():
        calls.append(1)
        return await worker.maintenance_backup()
    status = await run_legacy_retirement(backup)
    assert status == {"state": "refused", "reason": "legacy_retirement_domains_rolled_back",
                      "domains": ["seraph.guardian.v1"], "backup_path": None}
    # No backup, no marker: this install keeps its legacy path and the next start tries again.
    assert calls == [] and not await legacy_retired() and await _events(RETIREMENT_EVENT) == []
    from src.runtime_plugins.guardian_turns import guardian_runtime_status
    assert (await guardian_runtime_status())["loop"] == "legacy.guardian"


async def test_without_the_owner_lease_the_retirement_waits(workspace_db):  # noqa: F811
    async def never():
        raise AssertionError("no backup without the lease")
    status = await run_legacy_retirement(never)
    assert (status["state"], status["reason"]) == ("deferred", "composition_owner_lease_missing")
    assert not await legacy_retired()


# ------------------------------------------------------------------------- after the retirement

async def test_after_the_retirement_legacy_is_no_target_and_each_legacy_loop_is_a_typed_block(leased):
    _root, worker = leased
    assert (await run_legacy_retirement(worker.maintenance_backup))["state"] == "retired"
    from src.runtime_plugins.bridge import CordisHost
    for domain in ("seraph.agent-loop.v1", "seraph.browser.v1", "seraph.goals.v1"):
        with pytest.raises(CompositionBindingError) as refused:
            await transition_domain(domain, "legacy", host=CordisHost(), actor="operator:test")
        assert refused.value.reason_code == LEGACY_RETIRED_REASON
    # A row still legacy-owned after the retirement runs no in-process loop: each says why and how to fix it.
    from src.runtime_plugins.agent_turns import chat_route, chat_runtime_status
    from src.runtime_plugins.board_worker_turns import board_worker_runtime_status
    from src.runtime_plugins.guardian_turns import guardian_runtime_status
    for status in (await chat_runtime_status(CordisHost()), await guardian_runtime_status(CordisHost()),
                   await board_worker_runtime_status(CordisHost())):
        assert (status["loop"], status["reason"]) == ("blocked", LEGACY_LOOP_RETIRED_REASON)
        assert "pre-retirement backup" in status["recovery"]
    assert chat_route(await chat_runtime_status(CordisHost())) == "blocked"


async def test_the_api_refuses_a_legacy_target_before_any_drain(leased, monkeypatch):
    _root, worker = leased
    assert (await run_legacy_retirement(worker.maintenance_backup))["state"] == "retired"
    from types import SimpleNamespace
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

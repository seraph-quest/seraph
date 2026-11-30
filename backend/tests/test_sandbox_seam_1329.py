"""#1329 (ADR-036 §5): the sandbox, process and tool-package capability seam ``seraph.sandbox.v1``.

The domain row, its bundle and operator-only cutover, the inventory rows it now
owns, the seam's activation, and every consumer gate: the tool registry,
``run_command``, ``start_process``, the tool-package supervisor start, the
native tool-package claim and the dispatcher preflight. Each refusal happens
before any child process exists. Stopping, listing and reading processes that
already run keep working while the seam is down. The generic seam mechanics
are covered by ``test_browser_seam_1327.py``.
"""
from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from config.settings import settings
from src.db.models import AuditEvent, RuntimeCompositionState
from src.runtime_plugins import capability_seams
from src.runtime_plugins.capability_seams import ACTIVATED_EVENT, DEACTIVATED_EVENT, CapabilitySeam, SeamBlock
from src.runtime_plugins.cutover import OPERATOR_ONLY_DOMAINS, PROOF_GATED_DOMAINS, cutover_manifest
from src.runtime_plugins.ownership import (CAPABILITY_SEAM_DOMAINS, DOMAIN_PROVIDERS, OPTIONAL_DOMAIN_INTRODUCTIONS,
                                           OPTIONAL_DOMAINS, SANDBOX_DOMAIN, legacy_composition_digest)
from src.runtime_plugins.sandbox_seam import (SPAWNING_TOOLS, UNAVAILABLE_CODE, SandboxCapabilityUnavailable,
                                              sandbox_seam, withhold_spawning_tools)
from src.runtime_plugins.trust import DOMAIN_BUNDLES, is_pinned_domain
from src.tools import process_tools
from src.tools.process_tools import process_runtime_manager

_SANDBOX_ROWS = {
    "src.tools.process_limit_bootstrap:main", "src.tools.process_tools:ProcessRuntimeManager.start_process",
    "src.tools.process_tools:run_owned_argv", "src.tools.process_tools:_BoundedPipeCapture.__init__",
    "src.execution.tool_package_runner:execute", "src.execution.tool_package_runner:_reap_in_owner",
    "src.execution.tool_package_supervisor:run_isolated", "src.execution.tool_package_supervisor:main",
    "src.work_board.tool_package_native:execute"}


@pytest.fixture(autouse=True)
def reset_process_runtime():
    process_runtime_manager.reset_for_tests()
    yield
    process_runtime_manager.reset_for_tests()


def _block(reason: str = "capability_owner_blocked") -> None:
    sandbox_seam.phase = "attached"
    sandbox_seam.block = SeamBlock(SANDBOX_DOMAIN, "Sandbox capability", "blocked", reason)


def _script() -> str:
    """A workspace script argument (inline ``-c`` is refused by validation, before the seam)."""
    root = Path(settings.workspace_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / "sandbox_seam_print.py").write_text("print(1)\n", encoding="utf-8")
    return '["sandbox_seam_print.py"]'


def _no_spawn(monkeypatch, *modules):
    spawned = []
    for module in modules:
        monkeypatch.setattr(module.subprocess, "Popen", lambda *args, **kwargs: spawned.append(args))
    return spawned


# ------------------------------------------------------------------ tables

def test_the_sandbox_seam_is_an_optional_capability_domain_moved_only_by_an_operator():
    assert SANDBOX_DOMAIN == "seraph.sandbox.v1"
    assert SANDBOX_DOMAIN in CAPABILITY_SEAM_DOMAINS and SANDBOX_DOMAIN in OPTIONAL_DOMAINS
    assert OPTIONAL_DOMAIN_INTRODUCTIONS[SANDBOX_DOMAIN] == "1329"
    assert DOMAIN_BUNDLES[SANDBOX_DOMAIN] == "seraph-capabilities" and DOMAIN_PROVIDERS[SANDBOX_DOMAIN] == "python"
    assert not is_pinned_domain(SANDBOX_DOMAIN)
    entry = next(item for item in cutover_manifest() if item.domain == SANDBOX_DOMAIN)
    assert entry.prerequisites == ()
    assert SANDBOX_DOMAIN in OPERATOR_ONLY_DOMAINS and SANDBOX_DOMAIN not in PROOF_GATED_DOMAINS
    from src.runtime_plugins.composition import BUILD_FILES, KNOWN_PLUGINS
    assert SANDBOX_DOMAIN in KNOWN_PLUGINS
    assert {"src/plugins/sandbox/index.ts", "dist/src/plugins/sandbox/index.js"} <= set(BUILD_FILES)
    reviewed = json.loads((Path(__file__).resolve().parents[2] / "runtime/cordis/profile.json").read_text())
    spec = next(item for item in reviewed["plugins"] if item["id"] == SANDBOX_DOMAIN)
    assert spec == {"id": SANDBOX_DOMAIN, "required": False, "dependencies": [], "config": {}}
    # The seam owns no route: its consumers are executors and the tool registry.
    assert sandbox_seam.route_prefixes == () and capability_seams.seam(SANDBOX_DOMAIN) is sandbox_seam


def test_every_sandbox_inventory_row_is_owned_by_the_seam_with_no_gap_left():
    from src.runtime_plugins.inventory import GAP_OWNERS, GAPS, OWNERS, PLANNED_SEAMS
    owned = {row.key: row for row in OWNERS if row.domain == SANDBOX_DOMAIN}
    assert _SANDBOX_ROWS <= set(owned)
    assert {row.bundle for row in owned.values()} == {"seraph-capabilities"}
    assert not [row for row in GAPS if row.owner == "#1329" or row.target == SANDBOX_DOMAIN]
    assert "#1329" not in GAP_OWNERS and SANDBOX_DOMAIN not in PLANNED_SEAMS
    lifespan = {key for key in owned if key.startswith("src.app:_lifespan_services[")}
    assert lifespan == {f"src.app:_lifespan_services[step=sandbox_seam.{step}]" for step in ("begin", "attach", "detach")}


# ------------------------------------------------------------------ introduction

def _sync_db(path: Path, domains):
    from sqlalchemy import create_engine, text
    from sqlmodel import SQLModel
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        for domain in domains:
            connection.execute(text(
                "INSERT INTO runtime_composition_states (runtime_domain, owner_kind, epoch, composition_digest, "
                "state, recovery_receipt_ref, provider) VALUES (:d, 'legacy', 1, :g, 'ready', NULL, 'python')"),
                {"d": domain, "g": legacy_composition_digest(domain)})
    return engine


def _rows_and_events(connection):
    from sqlalchemy import text
    rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
        "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
        "FROM runtime_composition_states"))}
    events = [json.loads(item) for item in connection.execute(text(
        "SELECT details_json FROM audit_events WHERE event_type = 'runtime_composition_domain_introduced'")).scalars()]
    return rows, events


_LEGACY_ROW = ("legacy", 1, legacy_composition_digest(SANDBOX_DOMAIN), "ready", None, "python")


def test_an_inventory_missing_only_the_sandbox_row_gains_it_once_audited(tmp_path):
    from src.runtime_plugins.ownership import PRE_OPTIONAL_DOMAINS, introduce_optional_domains_sync
    others = tuple(domain for domain in OPTIONAL_DOMAINS if domain != SANDBOX_DOMAIN)
    engine = _sync_db(tmp_path / "missing.db", (*PRE_OPTIONAL_DOMAINS, *others))
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == [SANDBOX_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []  # a second run adds nothing
        rows, events = _rows_and_events(connection)
    engine.dispose()
    assert rows[SANDBOX_DOMAIN] == _LEGACY_ROW
    assert [(item["runtime_domain"], item["introduced_by"], item["optional"]) for item in events] == [
        (SANDBOX_DOMAIN, "1329", True)]


def test_an_inventory_holding_only_the_sandbox_row_keeps_it_and_gains_the_others(tmp_path):
    from sqlalchemy import text
    from src.runtime_plugins.ownership import PRE_OPTIONAL_DOMAINS, introduce_optional_domains_sync
    engine = _sync_db(tmp_path / "only.db", (*PRE_OPTIONAL_DOMAINS, SANDBOX_DOMAIN))
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 3 WHERE runtime_domain = :d"),
                           {"d": SANDBOX_DOMAIN})
    with engine.begin() as connection:
        added = introduce_optional_domains_sync(connection)
        rows, events = _rows_and_events(connection)
    engine.dispose()
    assert SANDBOX_DOMAIN not in added and set(added) == set(OPTIONAL_DOMAINS) - {SANDBOX_DOMAIN}
    assert rows[SANDBOX_DOMAIN][1] == 3  # the existing row is never touched
    assert SANDBOX_DOMAIN not in {item["runtime_domain"] for item in events}


@pytest.mark.asyncio
async def test_init_db_re_adds_a_deleted_sandbox_row_as_its_legacy_owner(db):
    from sqlalchemy import delete
    from src.db.engine import get_session, init_db
    await init_db()
    async with get_session() as session:
        await session.execute(delete(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == SANDBOX_DOMAIN))
    await init_db()
    async with db() as session:
        row = await session.get(RuntimeCompositionState, SANDBOX_DOMAIN)
        details = (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == "runtime_composition_domain_introduced"))).scalars().all()
    assert (row.owner_kind, row.epoch, row.composition_digest, row.state, row.provider) == (
        "legacy", 1, legacy_composition_digest(SANDBOX_DOMAIN), "ready", "python")
    introduced = [item for item in map(json.loads, details) if item["runtime_domain"] == SANDBOX_DOMAIN]
    assert [(item["introduced_by"], item["owner_kind"]) for item in introduced] == [("1329", "legacy")]


# ------------------------------------------------------------------ activation

async def _set_row(**values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == SANDBOX_DOMAIN).values(**values))


async def _events(db, event_type):
    async with db() as session:
        details = (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == event_type))).scalars().all()
    return [item for item in map(json.loads, details) if item.get("domain") == SANDBOX_DOMAIN]


def test_an_unattached_seam_serves_as_before():
    seam = CapabilitySeam(SANDBOX_DOMAIN, capability="Sandbox capability")
    assert seam.evaluate() is None and seam.status()["state"] == "unmanaged"
    assert sandbox_seam.phase == "unmanaged" and withhold_spawning_tools(["kept"]) == ["kept"]


@pytest.mark.asyncio
async def test_a_legacy_owner_activates_and_an_operator_transition_closes_it_at_once(db):
    from src.db.engine import init_db
    from src.runtime_plugins.bridge import cordis_host
    await init_db()
    status = await sandbox_seam.attach(cordis_host, bundles=None)
    assert (status["state"], status["owner_kind"], status["epoch"], status["provider"]) == (
        "active", "legacy", 1, "python")
    await _set_row(state="blocked", epoch=2)
    await capability_seams.refresh_seam(SANDBOX_DOMAIN)
    assert sandbox_seam.evaluate().reason == "capability_owner_blocked"
    await sandbox_seam.detach()
    assert (sandbox_seam.status()["phase"], sandbox_seam.evaluate().reason) == ("detached", "runtime_stopped")
    receipt = {"domain": SANDBOX_DOMAIN, "owner_kind": "legacy", "epoch": 1, "provider": "python",
               "composition_digest": legacy_composition_digest(SANDBOX_DOMAIN), "boot_nonce_digest": None}
    assert await _events(db, ACTIVATED_EVENT) == [{**receipt, "state": "active"}]
    assert await _events(db, DEACTIVATED_EVENT) == [{"domain": SANDBOX_DOMAIN, "clean": True, "activation": receipt}]


@pytest.mark.asyncio
async def test_a_profile_without_the_capabilities_bundle_blocks_the_seam(db):
    from src.db.engine import init_db
    from src.runtime_plugins.bridge import cordis_host
    await init_db()
    status = await sandbox_seam.attach(cordis_host, bundles=("seraph-trust", "seraph-cockpit"), audit=False)
    assert (status["state"], status["reason"]) == ("blocked", "capability_bundle_not_selected")
    await sandbox_seam.detach()


@pytest.mark.asyncio
async def test_runtime_status_reports_the_sandbox_seam(client, db):
    from src.db.engine import init_db
    from src.runtime_plugins.bridge import cordis_host
    await init_db()
    await _set_row(state="blocked", epoch=2)
    await sandbox_seam.attach(cordis_host, bundles=None, audit=False)
    status = (await client.get("/api/runtime/status")).json()
    seams = {item["domain"]: item for item in status["capability_runtime"]["seams"]}
    assert (seams[SANDBOX_DOMAIN]["state"], seams[SANDBOX_DOMAIN]["reason"]) == ("blocked", "capability_owner_blocked")
    # Losing the seam blocks only process execution: chat, settings and management keep answering.
    for path in ("/health", "/api/tools", "/api/settings/artifact-storage", "/api/runtime/composition/domains"):
        assert (await client.get(path)).status_code != 503, path
    await sandbox_seam.detach()


# ------------------------------------------------------------------ consumers

def test_the_tool_registry_withholds_only_the_process_starting_tools():
    tools = [SimpleNamespace(name=name) for name in
             ("run_command", "start_process", "list_processes", "read_process_output", "stop_process", "read_file")]
    assert withhold_spawning_tools(tools) == tools  # unmanaged: unchanged
    _block()
    kept = [tool.name for tool in withhold_spawning_tools(tools)]
    assert kept == ["list_processes", "read_process_output", "stop_process", "read_file"]
    assert SPAWNING_TOOLS == {"run_command", "start_process"}


def test_the_agent_tool_set_withholds_spawning_tools_while_the_seam_is_down(monkeypatch):
    from src.agent import factory
    from src.tools.policy import filter_tools
    native = [process_tools.run_command, process_tools.start_process, process_tools.stop_process,
              process_tools.list_processes, process_tools.read_process_output]
    monkeypatch.setattr(factory, "discover_tools", lambda: native)
    monkeypatch.setattr(factory, "filter_tools", lambda tools, *args, **kwargs: list(tools)
                        if not kwargs.get("is_mcp") else filter_tools([], "full", is_mcp=True))
    monkeypatch.setattr(factory.mcp_manager, "get_tools", lambda: [])
    before = {tool.name for tool in factory.get_base_tools_and_active_skills()[0]}
    assert SPAWNING_TOOLS <= before
    _block()
    after = {tool.name for tool in factory.get_base_tools_and_active_skills()[0]}
    assert after == before - SPAWNING_TOOLS and "stop_process" in after


def test_run_command_is_refused_before_any_child_exists(monkeypatch):
    spawned = _no_spawn(monkeypatch, process_tools)
    _block()
    with pytest.raises(SandboxCapabilityUnavailable) as refused:
        process_runtime_manager.run_command(command="python3", args_json=_script())
    assert (refused.value.code, refused.value.reason) == (UNAVAILABLE_CODE, "capability_owner_blocked")
    # The tool renders the existing typed error path; nothing was spawned.
    result = process_tools.run_command(command="python3", args_json=_script())
    assert result == "Error: sandbox capability is unavailable (capability_owner_blocked)."
    assert spawned == []
    # The invocation-scoped worker root is reclaimed: the refusal leaves no runtime state behind.
    workers = process_tools._runtime_root() / "workers"
    assert not workers.exists() or not any(workers.iterdir())


def test_start_process_is_refused_before_its_log_file_or_child_exists(monkeypatch):
    spawned = _no_spawn(monkeypatch, process_tools)
    _block("cordis_boot_proof_missing")
    result = process_tools.start_process(command="python3", args_json=_script())
    assert result == "Error: sandbox capability is unavailable (cordis_boot_proof_missing)."
    assert spawned == [] and process_runtime_manager.list_all_processes() == []
    logs = process_tools._process_runtime_root()
    assert not any(logs.glob("*.log"))


@pytest.mark.skipif(not sys.platform.startswith("linux"),
                    reason="the verified process-group stop reads /proc; runs on the Linux CI")
def test_a_running_process_stays_stoppable_and_readable_while_the_seam_is_down():
    root = Path(settings.workspace_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / "sandbox_seam_wait.py").write_text(textwrap.dedent("""
        import signal
        print("parked", flush=True)
        signal.pause()
    """), encoding="utf-8")
    started = process_runtime_manager.start_process(command="python3", args_json='["sandbox_seam_wait.py"]')
    _block()
    assert [item["process_id"] for item in process_runtime_manager.list_all_processes()] == [started["process_id"]]
    assert process_runtime_manager.read_process_output(started["process_id"]) is not None
    stopped = process_runtime_manager.stop_process(started["process_id"], force=True)
    assert stopped is not None and (stopped["stopped"], stopped["cleanup_status"]) == (True, "stopped")
    assert stopped["registry_removed"] is True and process_runtime_manager.list_all_processes() == []


@pytest.mark.asyncio
async def test_the_tool_package_supervisor_is_refused_before_popen(monkeypatch, tmp_path):
    from src.execution import tool_package_runner
    from src.execution.tool_package_profile import ToolPackageBlocked
    spawned = _no_spawn(monkeypatch, tool_package_runner)
    before_dispatch = AsyncMock()
    _block()
    with pytest.raises(ToolPackageBlocked) as refused:
        await tool_package_runner.execute(tmp_path, {"deadline_at": 0}, before_dispatch=before_dispatch)
    assert refused.value.code == UNAVAILABLE_CODE and str(refused.value) == UNAVAILABLE_CODE
    assert spawned == [] and before_dispatch.await_count == 0


@pytest.mark.asyncio
async def test_native_tool_package_execution_is_refused_before_its_claim(monkeypatch):
    from src.execution.tool_package_profile import ToolPackageBlocked, canonical, digest
    from src.work_board import tool_package_native as native
    spec = SimpleNamespace(inputs={"a": 1}, run_fingerprint="fp", declared_authority={"pack": {}},
                           identity=SimpleNamespace(job_id="job-1"))
    projection = {"status": "queued", "deadline_at": "2030-01-01T00:00:00+00:00", "revision": 3,
                  "input_digest": digest(canonical(spec.inputs)), "run_fingerprint": "fp",
                  "declared_authority": {"pack": {}}, "lease": {"fencing_token": 1}}
    monkeypatch.setattr(native, "input_model", lambda task, inputs: None)
    monkeypatch.setattr(native, "is_authored", lambda capability: False)
    monkeypatch.setattr(native, "spec_for", lambda *args, **kwargs: spec)
    jobs = SimpleNamespace(get_job=AsyncMock(return_value=projection), claim_job=AsyncMock(),
                           record_effect=AsyncMock(), record_checkpoint=AsyncMock())
    task = SimpleNamespace(capability_id="work.json-format.v1", task_id="t1")
    _block()
    with pytest.raises(ToolPackageBlocked) as refused:
        await native.execute(task, SimpleNamespace(attempt_id="a1"), {}, jobs=jobs, runner="r", deadline=None, admission_only=False)
    assert refused.value.code == UNAVAILABLE_CODE
    # Queued, unclaimed, with no reservation or effect: cleanup_proven's pre-launch state.
    jobs.claim_job.assert_not_awaited(), jobs.record_checkpoint.assert_not_awaited()
    jobs.record_effect.assert_not_awaited()
    # Admission alone spawns nothing and still answers while the seam is down.
    admitted = await native.execute(task, SimpleNamespace(attempt_id="a1"), {}, jobs=jobs, runner="r", deadline=None,
                                    admission_only=True)
    assert admitted["admission_only"] is True


@pytest.mark.asyncio
async def test_the_dispatcher_preflight_blocks_tool_package_tasks_with_a_stable_code():
    from src.work_board.dispatcher import WorkBoardDispatcher, _stable_reason_code
    task = SimpleNamespace(capability_id="work.json-format.v1")
    _block()
    assert await WorkBoardDispatcher._capability_preflight(SimpleNamespace(), task, None, {}) == (
        UNAVAILABLE_CODE, "Process and tool-package execution is unavailable")
    assert _stable_reason_code(UNAVAILABLE_CODE) == UNAVAILABLE_CODE

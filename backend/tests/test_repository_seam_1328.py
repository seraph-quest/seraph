"""#1328 (ADR-036 §5): the repository-work capability seam ``seraph.repository.v1``.

The domain row and its additive introduction, its bundle and proof-gated (#1211)
cutover, the seam's activation, and every consumer gate: the routes, repository
Task admission, WorkBoard dispatch, iteration consent and execution, repair
proposals, publication, the native fixture and the sandbox launch chokepoint.
Each refusal happens before any claim, approval use, process, provider contact
or remote write. Losing the seam blocks only repository work; chat, settings,
inspection, cancel and recovery keep answering. Nothing here starts a process
or contacts a network.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select, text, update
from sqlmodel import SQLModel

from src.db.models import AuditEvent, RuntimeCompositionState
from src.runtime_plugins import capability_seams
from src.runtime_plugins.capability_seams import (ACTIVATED_EVENT, BLOCKED_EVENT, DEACTIVATED_EVENT,
                                                  CapabilitySeam, SeamBlock, register_seam, seam_for_path)
from src.runtime_plugins.cutover import (PROOF_GATED_DOMAINS, cutover_manifest,
                                         run_boot_cutover)
from src.runtime_plugins.ownership import (CAPABILITY_SEAM_DOMAINS, DOMAIN_PROVIDERS, DOMAINS,
                                           OPTIONAL_DOMAIN_INTRODUCTIONS, OPTIONAL_DOMAINS, PRE_OPTIONAL_DOMAINS,
                                           REPOSITORY_DOMAIN, introduce_optional_domains_sync,
                                           legacy_composition_digest)
from src.runtime_plugins.repository_seam import (EXEMPT_ROUTES, ROUTE_PREFIXES, UNAVAILABLE_CODE, repository_seam,
                                                 repository_work_block)
from src.runtime_plugins.trust import DOMAIN_BUNDLES, is_pinned_domain


def _block(reason="capability_owner_blocked"):
    """Close the seam as an attached, blocked owner would (no database needed)."""
    repository_seam.phase = "attached"
    repository_seam.block = SeamBlock(REPOSITORY_DOMAIN, "Repository work", "blocked", reason)


# ------------------------------------------------------------------ tables

def test_the_repository_seam_is_an_optional_capability_domain_cut_over_on_proof():
    assert REPOSITORY_DOMAIN == "seraph.repository.v1"
    assert REPOSITORY_DOMAIN in CAPABILITY_SEAM_DOMAINS and set(CAPABILITY_SEAM_DOMAINS) <= set(OPTIONAL_DOMAINS)
    assert DOMAINS == (*PRE_OPTIONAL_DOMAINS, *OPTIONAL_DOMAINS)
    assert OPTIONAL_DOMAIN_INTRODUCTIONS[REPOSITORY_DOMAIN] == "1328"
    assert DOMAIN_BUNDLES[REPOSITORY_DOMAIN] == "seraph-capabilities" and DOMAIN_PROVIDERS[REPOSITORY_DOMAIN] == "python"
    assert not is_pinned_domain(REPOSITORY_DOMAIN)
    entry = next(item for item in cutover_manifest() if item.domain == REPOSITORY_DOMAIN)
    assert entry.prerequisites == ()
    assert REPOSITORY_DOMAIN in PROOF_GATED_DOMAINS  # #1211: boot cuts it over on its own proof
    from src.runtime_plugins.composition import KNOWN_PLUGINS
    assert REPOSITORY_DOMAIN in KNOWN_PLUGINS
    reviewed = json.loads((Path(__file__).resolve().parents[2] / "runtime/cordis/profile.json").read_text())
    spec = next(item for item in reviewed["plugins"] if item["id"] == REPOSITORY_DOMAIN)
    assert spec == {"id": REPOSITORY_DOMAIN, "required": False, "dependencies": [], "config": {}}


def test_every_former_1328_inventory_gap_is_owned_by_the_seam():
    from src.runtime_plugins import inventory
    assert not [row.key for row in inventory.GAPS if row.target == REPOSITORY_DOMAIN or row.owner == "#1328"]
    assert "#1328" not in inventory.GAP_OWNERS and REPOSITORY_DOMAIN not in inventory.PLANNED_SEAMS
    owned = {row.key for row in inventory.OWNERS if row.domain == REPOSITORY_DOMAIN}
    for key in ("src.execution.repo_supervisor:main", "src.execution.repo_supervisor:run_command",
                "src.workflows.repo_repair_source:execute_repository_iteration",
                "src.workflows.repo_publication:RepoPublicationService.execute",
                "src.api.workflows_repo_change_ops:_recover_repo_change_after_restart_inner",
                "src.runtime_plugins.application:_full_services[step=repository_seam.attach]"):
        assert key in owned, key
    assert all(row.bundle == "seraph-capabilities" for row in inventory.OWNERS if row.domain == REPOSITORY_DOMAIN)


def test_the_seam_owns_the_repository_routes_and_registers_by_domain():
    for path in ("/api/workflows/repo-repair/j1/resume", "/api/workflows/repo-change/preview",
                 "/api/capabilities/github/repo-publication/prepare"):
        assert seam_for_path(path) is repository_seam, path
    for path in ("/api/workflows", "/api/workflows/runs", "/api/settings/repo-sandbox", "/api/chat",
                 "/api/capabilities", "/api/workflows/repo-repairx/j1", "/api/runtime/status"):
        assert seam_for_path(path) is not repository_seam, path
    assert ROUTE_PREFIXES and all(prefix.endswith("/") for prefix in ROUTE_PREFIXES)
    with pytest.raises(ValueError):
        register_seam(CapabilitySeam(REPOSITORY_DOMAIN, capability="duplicate"))


@pytest.mark.parametrize("method,path,exempt", [
    ("GET", "/api/workflows/repo-repair/j1", True),
    ("GET", "/api/workflows/repo-repair/j1/source-preview", True),
    ("POST", "/api/workflows/repo-repair/j1/source-recovery", True),
    ("POST", "/api/workflows/repo-repair/j1/resume", False),
    ("POST", "/api/workflows/repo-repair/j1/code-egress-consent", False),
    ("GET", "/api/workflows/repo-change/j1", True),
    ("POST", "/api/workflows/repo-change/j1/cancel", True),
    ("POST", "/api/workflows/repo-change/j1/retry", True),
    ("POST", "/api/workflows/repo-change/j1/recover", True),
    ("POST", "/api/workflows/repo-change/preview", False),
    ("POST", "/api/workflows/repo-change/j1/resume", False),
    ("GET", "/api/capabilities/github/repo-publication/jobs/p1", True),
    ("GET", "/api/capabilities/github/repo-publication/jobs/p1/patch", True),
    ("GET", "/api/capabilities/github/repo-publication/repairs/r1/jobs", True),
    ("POST", "/api/capabilities/github/repo-publication/jobs/p1/cancel", True),
    ("POST", "/api/capabilities/github/repo-publication/jobs/p1/reconcile", True),
    ("POST", "/api/capabilities/github/repo-publication/jobs/p1/close-capacity", True),
    ("POST", "/api/capabilities/github/repo-publication/prepare", False),
    ("POST", "/api/capabilities/github/repo-publication/jobs/p1/execute", False),
    # Exemption is per method and exact path.
    ("POST", "/api/workflows/repo-repair/j1", False),
    ("GET", "/api/workflows/repo-change/j1/cancel", False),
    ("POST", "/api/workflows/repo-change/j1/cancel/", False),
    ("POST", "/api/workflows/repo-change/j1/x/cancel", False),
])
def test_only_inspection_data_management_and_recovery_routes_are_exempt(method, path, exempt):
    assert repository_seam.serves(path)
    assert repository_seam.exempt(method, path) is exempt
    assert len(EXEMPT_ROUTES) == 13


# ------------------------------------------------------------------ migration

def test_a_post_1208_install_gains_one_audited_repository_row_once(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'post1208.db'}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        for domain in PRE_OPTIONAL_DOMAINS:
            connection.execute(text(
                "INSERT INTO runtime_composition_states (runtime_domain, owner_kind, epoch, composition_digest, "
                "state, recovery_receipt_ref, provider) VALUES (:d, 'legacy', 1, :g, 'ready', NULL, 'python')"),
                {"d": domain, "g": legacy_composition_digest(domain)})
    with engine.begin() as connection:
        assert REPOSITORY_DOMAIN in introduce_optional_domains_sync(connection)
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        row = connection.execute(text(
            "SELECT owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states WHERE runtime_domain = :d"), {"d": REPOSITORY_DOMAIN}).one()
        events = [json.loads(item) for item in connection.execute(text(
            "SELECT details_json FROM audit_events WHERE event_type = 'runtime_composition_domain_introduced'"
        )).scalars()]
    engine.dispose()
    assert tuple(row) == ("legacy", 1, legacy_composition_digest(REPOSITORY_DOMAIN), "ready", None, "python")
    assert [(item["introduced_by"], item["optional"]) for item in events
            if item["runtime_domain"] == REPOSITORY_DOMAIN] == [("1328", True)]


def _optional_db(path, present):
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        for domain in (*PRE_OPTIONAL_DOMAINS, *present):
            connection.execute(text(
                "INSERT INTO runtime_composition_states (runtime_domain, owner_kind, epoch, composition_digest, "
                "state, recovery_receipt_ref, provider) VALUES (:d, 'legacy', 1, :g, 'ready', NULL, 'python')"),
                {"d": domain, "g": legacy_composition_digest(domain)})
    return engine


def _names_and_events(connection):
    names = {row[0] for row in connection.execute(text("SELECT runtime_domain FROM runtime_composition_states"))}
    events = [json.loads(item)["runtime_domain"] for item in connection.execute(text(
        "SELECT details_json FROM audit_events WHERE event_type = 'runtime_composition_domain_introduced'"
    )).scalars()]
    return names, events


def test_only_the_repository_row_missing_gains_exactly_it(tmp_path):
    others = [domain for domain in OPTIONAL_DOMAINS if domain != REPOSITORY_DOMAIN]
    engine = _optional_db(tmp_path / "missing.db", others)
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == [REPOSITORY_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        names, events = _names_and_events(connection)
    engine.dispose()
    assert names == set(DOMAINS) and events == [REPOSITORY_DOMAIN]


def test_only_the_repository_row_present_keeps_it_and_adds_the_others(tmp_path):
    engine = _optional_db(tmp_path / "present.db", [REPOSITORY_DOMAIN])
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 5 WHERE runtime_domain = :d"),
                           {"d": REPOSITORY_DOMAIN})
    with engine.begin() as connection:
        added = introduce_optional_domains_sync(connection)
        names, events = _names_and_events(connection)
        epoch = connection.execute(text("SELECT epoch FROM runtime_composition_states WHERE runtime_domain = :d"),
                                   {"d": REPOSITORY_DOMAIN}).scalar_one()
    engine.dispose()
    assert added == [domain for domain in OPTIONAL_DOMAINS if domain != REPOSITORY_DOMAIN]
    assert REPOSITORY_DOMAIN not in events and names == set(DOMAINS) and epoch == 5


@pytest.mark.asyncio
async def test_init_db_re_adds_a_deleted_repository_row_as_its_legacy_owner(db):
    from sqlalchemy import delete
    from src.db.engine import get_session, init_db
    await init_db()
    async with get_session() as session:
        await session.execute(delete(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == REPOSITORY_DOMAIN))
    await init_db()
    async with db() as session:
        row = await session.get(RuntimeCompositionState, REPOSITORY_DOMAIN)
        introduced = [json.loads(item) for item in (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == "runtime_composition_domain_introduced"))).scalars().all()]
    assert (row.owner_kind, row.epoch, row.state, row.composition_digest) == (
        "legacy", 1, "ready", legacy_composition_digest(REPOSITORY_DOMAIN))
    assert [(item["runtime_domain"], item["introduced_by"]) for item in introduced
            if item["runtime_domain"] == REPOSITORY_DOMAIN][-1] == (REPOSITORY_DOMAIN, "1328")


# ------------------------------------------------------------------ activation

async def _set_row(**values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == REPOSITORY_DOMAIN).values(**values))


async def _events(db, event_type):
    async with db() as session:
        return [json.loads(item) for item in (await session.execute(select(AuditEvent.details_json).where(
            AuditEvent.event_type == event_type))).scalars().all()]


@pytest.mark.asyncio
async def test_boot_cuts_the_repository_seam_over_only_on_its_proof(db):
    """#1211: proof-gated. A boot whose running tree proves the plugin cuts the seam over once."""
    from src.db.engine import init_db
    from tests.test_cordis_services_core import _boot_host
    await init_db()
    receipts = {item["runtime_domain"]: item for item in await run_boot_cutover(_boot_host({REPOSITORY_DOMAIN: "d" * 64}))}
    assert (receipts[REPOSITORY_DOMAIN]["action"], receipts[REPOSITORY_DOMAIN]["state"]) == ("cut_over", "ready")
    async with db() as session:
        row = await session.get(RuntimeCompositionState, REPOSITORY_DOMAIN)
    assert (row.owner_kind, row.epoch, row.state) == ("cordis", 2, "ready")


@pytest.mark.asyncio
async def test_a_legacy_owner_activates_and_an_operator_transition_closes_it_at_once(db):
    from src.db.engine import init_db
    from src.runtime_plugins.bridge import cordis_host
    await init_db()
    assert repository_seam.evaluate() is None  # unmanaged: serves as before
    repository_seam.begin()
    assert repository_seam.evaluate().reason == "capability_not_activated"
    status = await repository_seam.attach(cordis_host, bundles=None)
    assert (status["state"], status["owner_kind"], status["epoch"], status["provider"]) == (
        "active", "legacy", 1, "python")
    await _set_row(state="blocked", epoch=2)
    await capability_seams.refresh_seam(REPOSITORY_DOMAIN)
    assert repository_seam.evaluate().reason == "capability_owner_blocked"
    await _set_row(state="ready")
    await capability_seams.refresh_seam(REPOSITORY_DOMAIN)
    assert repository_seam.evaluate() is None and repository_seam.status()["epoch"] == 2
    await repository_seam.detach()
    assert repository_seam.evaluate().reason == "runtime_stopped"
    assert [item["epoch"] for item in await _events(db, ACTIVATED_EVENT)] == [1, 2]
    assert [item["activation"]["epoch"] for item in await _events(db, DEACTIVATED_EVENT)] == [1, 2]
    assert await _events(db, BLOCKED_EVENT) == [{"domain": REPOSITORY_DOMAIN, "state": "blocked",
                                                 "reason": "capability_owner_blocked"}]


@pytest.mark.asyncio
async def test_a_profile_without_the_capabilities_bundle_blocks_repository_work(db):
    from src.db.engine import init_db
    from src.runtime_plugins.bridge import cordis_host
    await init_db()
    status = await repository_seam.attach(cordis_host, bundles=("seraph-trust", "seraph-cockpit"), audit=False)
    assert (status["state"], status["reason"]) == ("blocked", "capability_bundle_not_selected")
    assert repository_work_block() == UNAVAILABLE_CODE
    await repository_seam.detach()


# ------------------------------------------------------------------ routes

@pytest.mark.asyncio
async def test_a_blocked_seam_answers_the_typed_503_and_inspection_and_recovery_keep_serving(client, db):
    from src.db.engine import init_db
    from src.runtime_plugins.bridge import cordis_host
    await init_db()
    await _set_row(state="blocked", epoch=2)
    await repository_seam.attach(cordis_host, bundles=None, audit=False)
    for method, path in (("POST", "/api/workflows/repo-change/preview"),
                         ("POST", "/api/workflows/repo-repair/j1/resume"),
                         ("POST", "/api/workflows/repo-repair/j1/code-egress-consent"),
                         ("POST", "/api/workflows/repo-change/j1/resume"),
                         ("POST", "/api/capabilities/github/repo-publication/prepare"),
                         ("POST", "/api/capabilities/github/repo-publication/jobs/p1/execute")):
        response = await client.request(method, path, json={})
        assert response.status_code == 503, (method, path, response.text)
        assert response.json()["detail"] == {
            "code": "capability_owner_blocked", "automatic_retry": False,
            "recovery_action": "finish_owner_transition", "domain": REPOSITORY_DOMAIN, "state": "blocked",
            "recovery": repository_seam.evaluate().recovery}, (method, path)
    for method, path in (("GET", "/api/workflows/repo-change/j1"), ("POST", "/api/workflows/repo-change/j1/cancel"),
                         ("POST", "/api/workflows/repo-change/j1/recover"),
                         ("GET", "/api/workflows/repo-repair/j1"),
                         ("GET", "/api/capabilities/github/repo-publication/jobs/p1"),
                         ("POST", "/api/capabilities/github/repo-publication/jobs/p1/cancel")):
        try:
            response = await client.request(method, path, json={})
        except Exception:  # noqa: BLE001 - the handler ran (and refused these synthetic ids): not gated
            continue
        assert not (response.status_code == 503 and REPOSITORY_DOMAIN in response.text), (method, path)
    for path in ("/health", "/api/settings/repo-sandbox", "/api/runtime/composition/domains", "/api/workflows"):
        assert (await client.get(path)).status_code != 503, path
    status = (await client.get("/api/runtime/status")).json()
    seams = {item["domain"]: item for item in status["capability_runtime"]["seams"]}
    assert (seams[REPOSITORY_DOMAIN]["state"], seams[REPOSITORY_DOMAIN]["reason"]) == (
        "blocked", "capability_owner_blocked")
    await repository_seam.detach()


# ------------------------------------------------------------------ consumers

def test_an_unmanaged_seam_admits_and_repository_work_block_falls_through_to_the_route_block(monkeypatch):
    assert repository_seam.phase == "unmanaged"
    monkeypatch.setattr("src.model_fabric.near_tee_vertical.repository_repair_route_block", lambda: None)
    assert repository_work_block() is None
    monkeypatch.setattr("src.model_fabric.near_tee_vertical.repository_repair_route_block", lambda: "route_x")
    assert repository_work_block() == "route_x"
    _block()
    assert repository_work_block() == UNAVAILABLE_CODE


@pytest.mark.parametrize("executor", ["rootless", "rootful", "local", "node"])
def test_every_sandbox_launch_is_refused_before_any_container_or_supervisor(executor):
    from src.execution.repo_node import NodeRepoRepairExecutor
    from src.execution.repo_sandbox import (LocalRepoRepairExecutor, RepositoryCapabilityRefused,
                                            RootfulDockerRepoSandbox, RootlessDockerRepoSandbox)
    cls = {"rootless": RootlessDockerRepoSandbox, "rootful": RootfulDockerRepoSandbox,
           "local": LocalRepoRepairExecutor, "node": NodeRepoRepairExecutor}[executor]
    # No configuration at all: any step past the gate would fail on a missing attribute instead.
    sandbox = object.__new__(cls)
    _block("cordis_boot_proof_missing")
    # A job no owner admitted under the seam (no ``repository_seam_admitted``).
    with pytest.raises(RepositoryCapabilityRefused) as refused:
        sandbox.execute_job(SimpleNamespace(), before_dispatch=lambda: pytest.fail("dispatched"))
    # A proven pre-effect failure: the blocked terminal status at the admitted phase.
    assert (str(refused.value), refused.value.terminal_status, refused.value.phase) == (
        UNAVAILABLE_CODE, "blocked", "admitted")
    from src.api.workflows import _repo_change_error_code, _repo_change_execution_failure_status
    assert _repo_change_error_code(refused.value) == UNAVAILABLE_CODE
    assert _repo_change_execution_failure_status(refused.value, {"sandbox_profile": "repo-node24-npm-v1"}) == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["grant_repository_iteration_consent", "execute_repository_iteration"])
async def test_iteration_consent_and_execution_refuse_before_any_read(entry):
    from src.workflows import repo_repair_source
    from src.workflows.repo_repair import RepoRepairError
    _block()
    function = getattr(repo_repair_source, entry)
    with pytest.raises(RepoRepairError) as refused:
        if entry == "grant_repository_iteration_consent":
            await function(None, None, job_id="j", owner=None, request=None, general_task_service=None,
                           principal=None)
        else:
            await function(None, None, job_id="j", owner=None, request=None, principal=None)
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)


@pytest.mark.asyncio
async def test_publication_prepare_and_execute_refuse_before_any_job_or_github_write():
    from src.execution.repo_publication import PublicationError
    from src.workflows.repo_publication import RepoPublicationService
    service = object.__new__(RepoPublicationService)
    service.owned = AsyncMock(side_effect=AssertionError("read the job"))
    _block()
    for call in (service.prepare(None, "p", "s"), service.execute("job", "p", "s")):
        with pytest.raises(PublicationError) as refused:
            await call
        assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    service.owned.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_repo_change_resume_is_refused_before_its_approval_or_claim(monkeypatch):
    from src.api import workflows
    get_job = AsyncMock(side_effect=AssertionError("read the job"))
    monkeypatch.setattr(workflows.durable_job_repository, "get_job", get_job)
    _block()
    with pytest.raises(HTTPException) as refused:
        await workflows._run_repo_change_after_approval(job={"job_id": "j"}, operator=None, approval_id="a")
    assert refused.value.status_code == 503 and refused.value.detail["code"] == UNAVAILABLE_CODE
    get_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_native_fixture_is_refused_before_any_workspace():
    from src.workflows.native_software_engineering import run_native_software_engineering_fixture
    _block()
    result = await run_native_software_engineering_fixture(None)
    assert (result["status"], result["reason_code"], result["provider"]) == ("blocked", UNAVAILABLE_CODE, None)


def test_repository_tasks_are_neither_offered_nor_run_while_the_seam_is_down():
    from src.native_tools.task_adapters import _repository_work_block_reason
    from src.work_board.general_task_native import _repository_route_blocked
    _block()
    assert _repository_work_block_reason("full") == UNAVAILABLE_CODE
    assert _repository_route_blocked() == {"verified": False, "blocked": True, "reason": UNAVAILABLE_CODE,
                                           "provider_contact_state": "not_started", "no_learning": True,
                                           "native_execution": True}


class _Jobs:
    def __init__(self, projection):
        self.projection, self.transitions = projection, []

    async def get_job(self, job_id):
        return dict(self.projection)

    async def transition_job(self, job_id, status, **kwargs):
        self.transitions.append((job_id, status, kwargs))
        return {**self.projection, "status": status}


@pytest.mark.asyncio
@pytest.mark.parametrize("capability,admission_only", [("engineering.repo-repair.v1", True),
                                                       ("engineering.repo-change.v1", False)])
async def test_workboard_repository_dispatch_records_a_pre_effect_block(monkeypatch, capability, admission_only):
    from src.work_board import dispatcher as module
    monkeypatch.setattr(module, "_build_repo_repair_executor_compat",
                        lambda: pytest.fail("built an executor"))
    jobs = _Jobs({"job_id": "root-1", "status": "running", "revision": 7,
                  "lease": {"owner": "worker-1", "fencing_token": 3}})
    dispatcher = module.WorkBoardDispatcher(jobs=jobs)
    monkeypatch.setattr(dispatcher, "_direct_job_identity",
                        lambda *args, **kwargs: ("root-1", "p", capability, None, "t:a"))
    monkeypatch.setattr(dispatcher, "_direct_input_digest", lambda *args, **kwargs: "d" * 64)
    _block()
    task = SimpleNamespace(capability_id=capability, task_id="t", owner_principal_id="p", owner_session_id="s")
    result = await dispatcher._execute_direct_adapter(task, SimpleNamespace(attempt_id="a"), {},
                                                      runtime_seconds=60, admission_only=admission_only)
    assert (result["status"], result["reason_code"]) == ("blocked", UNAVAILABLE_CODE)
    # Nothing is admitted: no durable root, transition or executor.
    assert jobs.transitions == [] and "job_id" not in result


# ------------------------------------------------------------------ admission races (review B1, B2, N5)

def test_an_admitted_job_launches_and_an_unadmitted_one_is_refused_typed():
    from src.execution.repo_sandbox import RepositoryCapabilityRefused, _require_repository_capability
    _block()
    _require_repository_capability(SimpleNamespace(repository_seam_admitted=True))  # admitted: never refused
    with pytest.raises(RepositoryCapabilityRefused) as refused:
        _require_repository_capability(SimpleNamespace())
    assert (refused.value.code, refused.value.launch_attempted, refused.value.terminal_status) == (
        UNAVAILABLE_CODE, False, "blocked")


@pytest.mark.asyncio
async def test_general_task_creation_with_repository_work_is_refused_before_the_route_block(monkeypatch):
    from src.work_board.general_task import GeneralTaskService
    from src.work_board.repository import BoardError
    service = object.__new__(GeneralTaskService)
    request = SimpleNamespace(idempotency_key="k", plan=SimpleNamespace(steps=[SimpleNamespace(tool_id="repository_work")]))
    monkeypatch.setattr("src.model_fabric.near_tee_vertical.repository_repair_route_block", lambda: "route_x")
    # Open seam: only the #1184 route block applies.
    with pytest.raises(BoardError) as routed:
        await service.create(None, None, request)
    assert routed.value.code == "route_x"
    _block()
    with pytest.raises(BoardError) as refused:
        await service.create(None, None, request)
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)


@pytest.mark.asyncio
async def test_planning_with_repository_work_is_refused_before_any_group_or_contact(monkeypatch):
    from src.work_board.general_task_planner import GeneralTaskPlanner
    from src.work_board.repository import BoardError
    planner = object.__new__(GeneralTaskPlanner)
    task_input = SimpleNamespace(inference_egress_acknowledged=True, limits=SimpleNamespace(max_inference_calls=1))
    descriptors = [SimpleNamespace(tool_id="repository_work")]
    monkeypatch.setattr("src.model_fabric.near_tee_vertical.repository_repair_route_block", lambda: "route_x")
    with pytest.raises(BoardError) as routed:
        await planner.propose(None, None, task_input, descriptors, 1, "k")
    assert routed.value.code == "route_x"
    _block()
    with pytest.raises(BoardError) as refused:
        await planner.propose(None, None, task_input, descriptors, 1, "k")
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)


# ------------------------------------------------------------------ last-step admission checks (review N1)

class _PublicationJobs:
    """The durable ledger as seen by publication ``execute``: consumption and claim are recorded, never done."""

    def __init__(self):
        self.resume_approved_job = AsyncMock(side_effect=AssertionError("approval consumed"))
        self.claim_job = AsyncMock(side_effect=AssertionError("job claimed"))


def _publication(monkeypatch, *, status, source_bound, close_in):
    """A publication service whose collaborators are inert; the seam closes inside ``close_in``."""
    from datetime import datetime, timedelta, timezone
    from src.workflows import repo_publication as module
    jobs = _PublicationJobs()
    monkeypatch.setattr(module, "jobs", jobs)
    preview = {"request": {"repair_job_id": "repair-1"}, "repair_binding": {"repository_ref": "repo"},
               "tested_input": {"base_files": {}}, "connection_id": "c1", "connection_revision": 1,
               "repository": "o/r", "github_consent": {}, "base_commit": "b" * 40}
    current = {"job_id": "pub-1", "status": status, "revision": 3, "declared_authority": {"approval_id": "a1"},
               "authority_digest": "d" * 64, "goal_id": "g", "goal_revision": 1, "budget_digest": "e" * 64}

    def closing(value):
        async def call(*args, **kwargs):
            _block()
            return value
        return call

    service = object.__new__(module.RepoPublicationService)
    service.owned = closing(current) if close_in == "owned" else AsyncMock(return_value=current)
    service.preview = lambda _current: preview
    service.view = AsyncMock(return_value={"status": status})
    approval = SimpleNamespace(id="a1", status="approved", expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    monkeypatch.setattr(module.approval_repository, "get",
                        closing(approval) if close_in == "approval" else AsyncMock(return_value=approval))
    monkeypatch.setattr("src.workflows.repo_repair_source.repository_publication_source_present",
                        AsyncMock(return_value=source_bound))
    if source_bound:
        service.refresh_project_source = AsyncMock()
        service.repair = AsyncMock(return_value=(preview["repair_binding"], preview["tested_input"], None, object()))
        service.tested_runtime_current = AsyncMock()
        connection = SimpleNamespace(id="c1", mode="active", revision=1)
        service.adapter = SimpleNamespace(_get_connection_row=AsyncMock(return_value=connection),
                                          get_connection=AsyncMock(return_value={"credential_configured": True}))
        monkeypatch.setattr(module, "require_consent", closing(None))
        monkeypatch.setattr(module, "SourceGit", lambda root: SimpleNamespace(root=root, head=lambda: "b" * 40))
        monkeypatch.setattr(module, "file_manifest", lambda root: {})
        monkeypatch.setattr(module, "equivalent", lambda *args: None)
        monkeypatch.setattr(module, "PrepareRequest", lambda **fields: SimpleNamespace(**fields))
    return service, jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("path,status,source_bound,close_in", [
    ("source_bound_consumption", "awaiting_approval", True, "consent"),
    ("plain_consumption", "awaiting_approval", False, "approval"),
    ("claim", "queued", False, "owned"),
])
async def test_publication_execute_decides_the_seam_last_before_consuming_or_claiming(
        monkeypatch, path, status, source_bound, close_in):
    from src.execution.repo_publication import PublicationError
    service, jobs = _publication(monkeypatch, status=status, source_bound=source_bound, close_in=close_in)
    with pytest.raises(PublicationError) as refused:
        await service.execute("pub-1", "p", "s")
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    # The approval is unconsumed and the job stays awaiting approval or queued.
    jobs.resume_approved_job.assert_not_awaited()
    jobs.claim_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_repo_change_resume_decides_the_seam_last_before_consuming_the_approval(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from src.api import workflows
    job = {"job_id": "j", "status": "awaiting_approval", "revision": 2, "declared_authority": {},
           "owner": {"kind": "user", "principal_id": "p"}, "authority_digest": "d" * 64}
    monkeypatch.setattr(workflows.durable_job_repository, "get_job", AsyncMock(return_value=job))
    resume = AsyncMock(side_effect=AssertionError("approval consumed"))
    monkeypatch.setattr(workflows.durable_job_repository, "resume_approved_job", resume)
    approval = SimpleNamespace(status="approved", details_json="{}",
                               expires_at=datetime.now(timezone.utc) + timedelta(hours=1))

    async def closing_get(_approval_id):
        _block()  # after the entry check, before the consumption
        return approval

    monkeypatch.setattr(workflows.approval_repository, "get", closing_get)
    operator = SimpleNamespace(principal=SimpleNamespace(principal_id="p"), session_id="s")
    with pytest.raises(HTTPException) as refused:
        await workflows._run_repo_change_after_approval(job=job, operator=operator, approval_id="a")
    assert refused.value.status_code == 503 and refused.value.detail["code"] == UNAVAILABLE_CODE
    resume.assert_not_awaited()

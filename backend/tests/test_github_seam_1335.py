"""#1335: the GitHub execution capability seam ``seraph.github.v1``.

The domain row and its additive optional-domain introduction, its bundle and
operator-only cutover, the inventory mapping, the boundary against the
repository seam, the shared capability-seam activation rules and every
admission point: a closed seam refuses new GitHub work at (or inside) its
admitting commit, before any run row, job, approval use, reservation, intent,
``gh`` start or GitHub contact, answers its routes with the shared typed 503,
and degrades nothing else. Admitted work runs to its end. ``gh`` is always the
injected fake runner and GitHub REST an ``httpx.MockTransport``.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, select, text, update
from sqlmodel import SQLModel

from src.db.models import (ApprovalRequest, GitHubActivityRun, GitHubActivitySource, ProjectSourceSnapshot,
                           RuntimeCompositionState, WorkflowRunState)
from src.extensions.github_followthrough import GitHubFollowthroughError, GitHubFollowthroughService
from src.integrations.github_activity import GitHubActivityError, GitHubActivityScope
from src.runtime_plugins import github_seam as seam_module
from src.runtime_plugins import inventory
from src.runtime_plugins.capability_seams import CapabilitySeam, seam, seam_for_path
from src.runtime_plugins.cutover import OPERATOR_ONLY_DOMAINS, PROOF_GATED_DOMAINS, cutover_manifest
from src.runtime_plugins.github_seam import (EXEMPT_ROUTES, PROVIDER_ROLES, ROUTE_PREFIXES, UNAVAILABLE_CODE,
                                             github_seam)
from src.runtime_plugins.ownership import (CAPABILITY_SEAM_DOMAINS, DOMAIN_PROVIDERS, DOMAINS, GITHUB_DOMAIN,
                                           OPTIONAL_DOMAIN_INTRODUCTIONS, OPTIONAL_DOMAINS, PRE_OPTIONAL_DOMAINS,
                                           REPOSITORY_DOMAIN, introduce_optional_domains_sync,
                                           legacy_composition_digest)
from src.runtime_plugins.profiles import BUNDLES, PROFILES
from src.runtime_plugins.trust import DOMAIN_BUNDLES, is_pinned_domain
from tests.test_general_task_planner import accounting_db, forbid_external_inference  # noqa: F401 - fixtures
from tests.test_github_activity import (DAY, WARSAW, clock, collect, enable, forbid_network, runner,  # noqa: F401
                                        service, sessions, world)

BUNDLE = "seraph-capabilities"
ORIGIN = {"Origin": "http://localhost:3001"}


def _new_seam() -> CapabilitySeam:
    """An unregistered seam of the same shape as the process one (the registry rejects a duplicate)."""
    return CapabilitySeam(GITHUB_DOMAIN, capability="GitHub execution", route_prefixes=ROUTE_PREFIXES,
                          exempt_routes=EXEMPT_ROUTES)


# ------------------------------------------------------------------ tables

def test_the_github_row_is_the_last_optional_capability_seam_in_the_capabilities_bundle():
    assert OPTIONAL_DOMAIN_INTRODUCTIONS[GITHUB_DOMAIN] == "1335" and OPTIONAL_DOMAINS[-1] == GITHUB_DOMAIN
    assert GITHUB_DOMAIN in CAPABILITY_SEAM_DOMAINS and DOMAINS == (*PRE_OPTIONAL_DOMAINS, *OPTIONAL_DOMAINS)
    assert DOMAIN_BUNDLES[GITHUB_DOMAIN] == BUNDLE == github_seam.bundle
    assert seam(GITHUB_DOMAIN) is github_seam
    assert GITHUB_DOMAIN in next(bundle for bundle in BUNDLES if bundle.name == BUNDLE).domains
    assert not is_pinned_domain(GITHUB_DOMAIN) and DOMAIN_PROVIDERS[GITHUB_DOMAIN] == "python"
    assert set(PROVIDER_ROLES) == {"activity", "source", "publication"}
    assert all(BUNDLE in profile.bundles for profile in PROFILES.values())


def test_the_boundary_leaves_repository_publication_and_the_connection_to_their_owners():
    # GitHub execution routes are this seam's ...
    for path in ("/api/capabilities/github/activity/collect", "/api/capabilities/github/project-source/sync",
                 "/api/capabilities/github/prepare", "/api/capabilities/github/jobs/j1/execute"):
        assert seam_for_path(path) is github_seam, path
    # ... repository publication is repository work (no double gate) ...
    from src.runtime_plugins.repository_seam import repository_seam  # noqa: F401 - registers the seam
    assert seam_for_path("/api/capabilities/github/repo-publication/prepare") is seam(REPOSITORY_DOMAIN)
    assert not github_seam.serves("/api/capabilities/github/repo-publication/jobs/j1/execute")
    # ... and the connection, its consent and revocation never contact GitHub.
    assert not github_seam.serves("/api/capabilities/github/connection")
    assert not github_seam.serves("/api/capabilities/github/connection/revoke")
    assert not github_seam.serves("/api/capabilities/github/preparex")


def test_boot_never_cuts_the_seam_over_and_it_needs_no_other_domain():
    entry = next(item for item in cutover_manifest() if item.domain == GITHUB_DOMAIN)
    assert entry.prerequisites == ()
    assert GITHUB_DOMAIN in OPERATOR_ONLY_DOMAINS and GITHUB_DOMAIN not in PROOF_GATED_DOMAINS
    assert not any(GITHUB_DOMAIN in item.prerequisites for item in cutover_manifest())


def test_every_github_inventory_row_has_the_seam_as_its_owner_and_no_gap_is_left():
    owned = {row.key for row in inventory.OWNERS if row.domain == GITHUB_DOMAIN}
    assert {"src.integrations.github_cli:GhCliReader._run", "src.integrations.github_cli:GhCliReader.alocate"} <= owned
    assert {key for key in owned if "_lifespan_services" in key} == {
        f"src.app:_lifespan_services[step=github_seam.{step}]" for step in ("begin", "attach", "detach")}
    assert all(row.bundle == BUNDLE and row.provider == "python" and not row.required
               for row in inventory.OWNERS if row.domain == GITHUB_DOMAIN)
    assert not any(row.target == GITHUB_DOMAIN for row in inventory.GAPS)
    assert GITHUB_DOMAIN not in inventory.PLANNED_SEAMS and "#1335" not in inventory.GAP_OWNERS
    for row in (*inventory.OWNERS, *inventory.GAPS):
        if row.key.startswith("src.integrations.github_cli:"):
            assert isinstance(row, inventory.Owner) and row.domain == GITHUB_DOMAIN, row.key


def test_every_github_execution_route_is_classified_gated_or_exempt():
    from src.extensions.github_followthrough import github_followthrough_router
    from src.integrations.github_activity import github_activity_router
    from src.integrations.project_source import project_source_router
    gated = {("POST", "/api/capabilities/github/activity/gh/check"),
             ("PUT", "/api/capabilities/github/activity/source"),
             ("POST", "/api/capabilities/github/activity/collect"),
             ("POST", "/api/capabilities/github/project-source/sync"),
             ("POST", "/api/capabilities/github/project-source/responses"),
             ("POST", "/api/capabilities/github/prepare"),
             ("POST", "/api/capabilities/github/jobs/{job_id}/execute")}
    seen = set()
    for router in (github_activity_router, project_source_router, github_followthrough_router):
        for route in router.routes:
            path = "/api" + route.path
            concrete = path.replace("{", "x").replace("}", "")
            if path.startswith("/api/capabilities/github/connection"):
                assert not github_seam.serves(concrete), path
                continue
            for method in route.methods:
                assert github_seam.serves(concrete), path
                seen.add((method, path))
                assert github_seam.exempt(method, concrete) == ((method, path) not in gated), (method, path)
    assert gated <= seen


# ------------------------------------------------------------------ migration

def _sync_db(path: Path, domains):
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as connection:
        for domain in domains:
            connection.execute(text(
                "INSERT INTO runtime_composition_states (runtime_domain, owner_kind, epoch, composition_digest, "
                "state, recovery_receipt_ref, provider) VALUES (:d, 'legacy', 1, :g, 'ready', NULL, 'python')"),
                {"d": domain, "g": legacy_composition_digest(domain)})
    return engine


def _introduced(connection):
    return [json.loads(item) for item in connection.execute(text(
        "SELECT details_json FROM audit_events WHERE event_type = 'runtime_composition_domain_introduced'")).scalars()]


def test_an_install_with_the_other_optional_rows_gains_one_audited_github_row_once(tmp_path):
    base = (*PRE_OPTIONAL_DOMAINS, *(domain for domain in OPTIONAL_DOMAINS if domain != GITHUB_DOMAIN))
    engine = _sync_db(tmp_path / "pre.db", base)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 4 "
                                "WHERE runtime_domain = 'seraph.memory.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == [GITHUB_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
            "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert set(rows) == set(DOMAINS)
    assert rows[GITHUB_DOMAIN] == ("legacy", 1, legacy_composition_digest(GITHUB_DOMAIN), "ready", None, "python")
    assert {row[0]: tuple(row[1:]) for row in before} == {domain: rows[domain] for domain in base}
    assert [(item["runtime_domain"], item["introduced_by"], item["optional"]) for item in events] == [
        (GITHUB_DOMAIN, "1335", True)]


def test_an_install_with_only_the_github_row_gains_the_others_and_keeps_it(tmp_path):
    engine = _sync_db(tmp_path / "only-github.db", (*PRE_OPTIONAL_DOMAINS, GITHUB_DOMAIN))
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 3 WHERE runtime_domain = :d"),
                           {"d": GITHUB_DOMAIN})
    others = [domain for domain in OPTIONAL_DOMAINS if domain != GITHUB_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == others
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        epoch = connection.execute(text("SELECT epoch FROM runtime_composition_states WHERE runtime_domain = :d"),
                                   {"d": GITHUB_DOMAIN}).scalar_one()
    engine.dispose()
    assert epoch == 3


# ------------------------------------------------------------------ activation

async def _seed():
    from src.db.engine import init_db
    await init_db()


async def _set_row(**values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == GITHUB_DOMAIN).values(**values))


@pytest.mark.asyncio
async def test_an_unattached_seam_admits_as_before(db):
    assert _new_seam().evaluate() is None
    assert github_seam.phase == "unmanaged" and seam_module.available()
    seam_module.require()
    seam_module.require_activity()
    await seam_module.admission_check(None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["blocked", "draining"])
async def test_a_non_ready_owner_refuses_with_the_typed_503_and_a_ready_one_reopens(db, state):
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    await _set_row(state=state, epoch=2)
    await github_seam.attach(cordis_host, bundles=None, audit=False)
    extra = {"domain": GITHUB_DOMAIN, "state": state, "reason": f"capability_owner_{state}",
             "recovery_action": "finish_owner_transition"}
    with pytest.raises(GitHubFollowthroughError) as refused:
        seam_module.require()
    assert (refused.value.code, refused.value.status_code, refused.value.extra) == (UNAVAILABLE_CODE, 503, extra)
    with pytest.raises(GitHubActivityError) as activity:
        seam_module.require_activity()
    assert (activity.value.code, activity.value.status_code, activity.value.extra) == (UNAVAILABLE_CODE, 503, extra)
    with pytest.raises(GitHubFollowthroughError):
        await seam_module.admission_check(None, None)
    await _set_row(state="ready", epoch=3)
    assert (await github_seam.refresh())["state"] == "active" and seam_module.available()


@pytest.mark.asyncio
async def test_a_cordis_owner_admits_only_while_the_child_proves_its_plugin(db):
    from tests.test_cordis_services_core import _boot_host
    await _seed()
    await _set_row(owner_kind="cordis", epoch=2, composition_digest="d" * 64)
    host = _boot_host({GITHUB_DOMAIN: "d" * 64})
    host.boot_nonce = "a" * 64
    item = _new_seam()
    assert (await item.attach(host, bundles=None, audit=False))["state"] == "active"
    host.state = "blocked"
    assert item.evaluate().reason == "cordis_boot_proof_missing"
    host.state = "ready"
    host.boot_nonce = "b" * 64
    assert item.evaluate().reason == "cordis_boot_nonce_changed"


@pytest.mark.asyncio
async def test_a_profile_without_the_capabilities_bundle_blocks(db):
    from src.runtime_plugins.bridge import cordis_host
    await _seed()
    status = await _new_seam().attach(cordis_host, bundles=("seraph-trust", "seraph-domains"), audit=False)
    assert (status["state"], status["reason"]) == ("blocked", "capability_bundle_not_selected")


# ------------------------------------------------------------------ routes

@pytest.mark.asyncio
async def test_a_blocked_seam_answers_execution_routes_with_503_and_keeps_the_rest(client, db):
    await _seed()
    seams = (await client.get("/api/runtime/status")).json()["capability_runtime"]["seams"]
    status = next(item for item in seams if item["domain"] == GITHUB_DOMAIN)
    assert (status["phase"], status["state"], status["roles"]) == (
        "attached", "active", ["activity", "publication", "source"])
    await _set_row(state="blocked", epoch=2)
    await github_seam.refresh()
    for method, path in (("POST", "activity/gh/check"), ("PUT", "activity/source"), ("POST", "activity/collect"),
                         ("POST", "project-source/sync"), ("POST", "project-source/responses"),
                         ("POST", "prepare"), ("POST", "jobs/j1/execute")):
        response = await client.request(method, "/api/capabilities/github/" + path, json={})
        assert response.status_code == 503, (method, path)
        detail = response.json()["detail"]
        assert (detail["code"], detail["domain"], detail["recovery_action"]) == (
            "capability_owner_blocked", GITHUB_DOMAIN, "finish_owner_transition"), path
    for method, path in (("GET", "activity"), ("POST", "activity/revoke"), ("GET", "project-source"),
                         ("GET", "jobs/j1"), ("POST", "jobs/j1/cancel"), ("POST", "jobs/j1/reconcile"),
                         ("GET", "connection"), ("POST", "connection/revoke")):
        response = await client.request(method, "/api/capabilities/github/" + path, json={})
        assert not (response.status_code == 503 and GITHUB_DOMAIN in response.text), (method, path)
    # Nothing else degrades: the seam is optional, and repository publication keeps its own seam.
    assert (await client.get("/api/tools")).status_code == 200
    response = await client.post("/api/capabilities/github/repo-publication/prepare", json={})
    assert GITHUB_DOMAIN not in response.text


# ------------------------------------------------------------------ gh activity

async def _runs():
    from src.db.engine import get_session
    async with get_session() as session:
        return (await session.execute(select(GitHubActivityRun))).scalars().all()


@pytest.mark.asyncio
async def test_a_closed_seam_refuses_the_login_check_and_the_enable_before_any_gh_starts(db, clock, service, runner):
    github_seam.begin()
    with pytest.raises(GitHubActivityError) as refused:
        await service.check_gh_login()
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    with pytest.raises(GitHubActivityError):
        await service.enable_source(owner_identity_id="identity-a", enabled_principal_id="principal-a",
                                    owner_session_id="root-a", expected_revision=0,
                                    scope=GitHubActivityScope(), acknowledged=True, expected_identity_id=101,
                                    expected_gh_entry_path="/opt/homebrew/bin/gh", allow_model_context=False)
    assert runner.calls == []
    from src.db.engine import get_session
    async with get_session() as session:
        assert (await session.execute(select(GitHubActivitySource))).scalars().all() == []


@pytest.mark.asyncio
async def test_a_closed_seam_refuses_a_collection_before_its_run_row_and_any_gh(db, clock, service, runner):
    await enable(service)
    calls = len(runner.calls)
    github_seam.begin()
    with pytest.raises(GitHubActivityError) as refused:
        await collect(service)
    assert refused.value.code == UNAVAILABLE_CODE
    assert len(runner.calls) == calls and await _runs() == []


@pytest.mark.asyncio
async def test_an_admitted_collection_runs_to_its_end_after_the_seam_closes(db, clock, service, runner, world):
    await enable(service)
    closed = []

    def close(_call):
        if not closed:
            github_seam.begin()  # the seam closes once the run row admitted the collection
            closed.append(seam_module.available())
    runner.on_call = close
    result = await collect(service)
    assert closed == [False] and result["status"] == "complete", result
    [run] = await _runs()
    assert run.status == "complete" and run.call_count > 1


@pytest.mark.asyncio
async def test_the_report_names_a_refused_collection_as_a_limitation(db, clock, service, runner, monkeypatch):
    from src.integrations import github_activity
    await enable(service)
    calls = len(runner.calls)
    monkeypatch.setattr(github_activity, "_service", lambda: service)
    github_seam.begin()
    result = await github_activity.collect_github_activity_for_report(DAY, WARSAW, trigger="scheduled")
    assert result == {"status": "skipped", "skipped": UNAVAILABLE_CODE}
    assert len(runner.calls) == calls and await _runs() == []


# ------------------------------------------------------------------ issue/PR source

@pytest.mark.asyncio
async def test_a_closed_seam_refuses_a_source_sync_before_any_github_read(accounting_db, monkeypatch):
    from tests.test_general_task_planner import prepare
    from tests.test_project_source import IssuesFixture, connected, github_item, scope
    _, owner = await prepare(accounting_db, monkeypatch)
    fixture = IssuesFixture([github_item(1)])
    source, connection = await connected(owner, fixture, monkeypatch)
    github_seam.begin()
    with pytest.raises(GitHubFollowthroughError) as refused:
        await source.sync(owner_principal_id=owner.principal_id, owner_session_id=owner.session_id,
                          scope=scope(connection))
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert fixture.calls == []
    async with accounting_db[2].accounting_sessions() as session:
        assert (await session.execute(select(ProjectSourceSnapshot))).scalars().all() == []


# ------------------------------------------------------------------ publication

class _GitHub:
    """api.github.com for one publication: the POST creates the object, a GET reads it back."""

    def __init__(self, action: str):
        self.action, self.calls, self.remote = action, [], {}
        self.on_resolve = None

    async def resolver(self, *_args):
        if self.on_resolve is not None:
            self.on_resolve()
        return ["93.184.216.34"]

    def handler(self, request):
        self.calls.append(request.method)
        if request.method == "POST":
            body = json.loads(request.content)
            self.remote.update(body, **({"number": 7} if self.action == "create_issue" else
                                        {"id": 9, "issue_url": "https://api.github.com/repos/acme/example/issues/7"}))
            raise httpx.ReadTimeout("accepted remote object, response lost", request=request)
        return httpx.Response(200, json=self.remote)


async def _publication(client, monkeypatch, tmp_path, action="create_issue"):
    from tests.test_github_finite_consent_vertical import actual_source_dossier
    owner, consent, goal, dossier_id, dossier_sha, _producer = await actual_source_dossier(client, monkeypatch, tmp_path)
    github = _GitHub(action)
    monkeypatch.setattr("src.extensions.github_followthrough.github_followthrough_service",
                        GitHubFollowthroughService(resolver=github.resolver,
                                                   transport=httpx.MockTransport(github.handler)))
    request = {"conversation_id": owner["session_id"], "goal_id": goal.id, "goal_revision": 1,
               "dossier_artifact_id": dossier_id, "dossier_sha256": dossier_sha,
               "connection_revision": consent["revision"], "action": action,
               "body": "Approved exact observed deadline", "idempotency_key": str(uuid.uuid4()),
               **({"title": "Observed deadline"} if action == "create_issue" else {"issue_number": 7})}
    return github, request


async def _publication_jobs():
    from src.db.engine import get_session
    async with get_session() as session:
        return (await session.execute(select(WorkflowRunState).where(
            WorkflowRunState.job_kind == "github_followthrough_v1"))).scalars().all()


async def _approval(approval_id):
    from src.db.engine import get_session
    async with get_session() as session:
        return (await session.get(ApprovalRequest, approval_id)).status


async def _reopen():
    from src.runtime_plugins.bridge import cordis_host
    assert (await github_seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_a_publication_refused_inside_its_admission_insert_leaves_no_job_or_approval(
        client, async_db, monkeypatch, tmp_path):
    """The seam closes while ``prepare``'s admission insert is open: the refusal comes from
    inside it, so no job, payload, approval or reservation exists and GitHub is not contacted."""
    from src.memory import evidence_dependencies
    github, request = await _publication(client, monkeypatch, tmp_path)
    real = evidence_dependencies.recheck_run_dependencies
    inside = []

    async def closing(db_session, run, dependencies):
        await real(db_session, run, dependencies)
        if run.job_kind == "github_followthrough_v1":
            inside.append(db_session.in_transaction())
            github_seam.begin()
    monkeypatch.setattr(evidence_dependencies, "recheck_run_dependencies", closing)
    response = await client.post("/api/capabilities/github/prepare", json=request, headers=ORIGIN)
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert (detail["code"], detail["domain"]) == (UNAVAILABLE_CODE, GITHUB_DOMAIN)
    assert inside == [True] and await _publication_jobs() == [] and github.calls == []
    from src.db.engine import get_session
    async with get_session() as session:
        assert not any("github" in (row.tool_name or "") for row in
                       (await session.execute(select(ApprovalRequest))).scalars().all())
    # Reopened, the same request is admitted once and pauses at its approval.
    monkeypatch.setattr(evidence_dependencies, "recheck_run_dependencies", real)
    await _reopen()
    prepared = await client.post("/api/capabilities/github/prepare", json=request, headers=ORIGIN)
    assert prepared.status_code == 200, prepared.text
    assert len(await _publication_jobs()) == 1 and github.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_a_seam_closed_inside_the_approval_consuming_transition_leaves_the_approval_unspent(
        client, async_db, monkeypatch, tmp_path):
    """``execute`` is admitted by the awaiting_approval -> queued transition that consumes
    the approval. A seam closing inside that writer rolls it back: the job still awaits
    its approval, which stays approved and unspent, with no lease, intent or contact."""
    from src.workflows import job_runtime
    github, request = await _publication(client, monkeypatch, tmp_path)
    view = (await client.post("/api/capabilities/github/prepare", json=request, headers=ORIGIN)).json()
    job_id = view["job_id"]
    assert (await client.post(f"/api/approvals/{view['approval_id']}/approve", headers=ORIGIN)).status_code == 200
    [before] = await _publication_jobs()
    before = (before.status, before.revision, before.fencing_token, before.effect_receipts_json)
    real = job_runtime._verify_native_child_sql_scope
    inside = []

    async def closing(db_session, run):
        await real(db_session, run)
        if run.run_identity == job_id and not inside:
            inside.append((db_session.in_transaction(), run.status))
            github_seam.begin()  # the seam closes while the admitting writer is open
    monkeypatch.setattr(job_runtime, "_verify_native_child_sql_scope", closing)
    response = await client.post(f"/api/capabilities/github/jobs/{job_id}/execute", headers=ORIGIN)
    assert response.status_code == 503 and response.json()["detail"]["code"] == UNAVAILABLE_CODE, response.text
    assert inside == [(True, "awaiting_approval")]
    [after] = await _publication_jobs()
    assert (after.status, after.revision, after.fencing_token, after.effect_receipts_json) == before
    assert after.lease_owner is None and before[0] == "awaiting_approval"
    assert await _approval(view["approval_id"]) == "approved" and github.calls == []
    # Once active again the same approved publication is sent exactly once.
    monkeypatch.setattr(job_runtime, "_verify_native_child_sql_scope", real)
    await _reopen()
    executed = await client.post(f"/api/capabilities/github/jobs/{job_id}/execute", headers=ORIGIN)
    assert executed.status_code == 200, executed.text
    assert executed.json()["status"] == "unknown_external_effect" and github.calls == ["POST"]
    assert await _approval(view["approval_id"]) == "consumed"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_an_admitted_publication_runs_to_its_external_call_after_the_seam_closes(
        client, async_db, monkeypatch, tmp_path):
    """Nothing asks the seam between admission and the POST: a seam that closes after the
    approval was consumed (here at the POST's DNS resolution) still sends exactly once."""
    github, request = await _publication(client, monkeypatch, tmp_path, action="create_comment")
    view = (await client.post("/api/capabilities/github/prepare", json=request, headers=ORIGIN)).json()
    assert (await client.post(f"/api/approvals/{view['approval_id']}/approve", headers=ORIGIN)).status_code == 200
    closed = []

    def close():
        github_seam.begin()
        closed.append(seam_module.available())
    github.on_resolve = close
    executed = await client.post(f"/api/capabilities/github/jobs/{view['job_id']}/execute", headers=ORIGIN)
    assert executed.status_code == 200, executed.text
    assert closed and not any(closed) and github.calls == ["POST"]
    assert executed.json()["status"] == "unknown_external_effect"
    # Recovery stays open while the seam is closed: reconcile reads the recorded effect back.
    github.on_resolve = None
    consent = (await client.get("/api/capabilities/github/connection")).json()
    recovered = await client.post(f"/api/capabilities/github/jobs/{view['job_id']}/reconcile",
                                  json={"remote_id": 9, "acknowledged_readback": True,
                                        "expected_connection_revision": consent["revision"]}, headers=ORIGIN)
    assert recovered.status_code == 200, recovered.text
    assert github.calls == ["POST", "GET"] and not seam_module.available()

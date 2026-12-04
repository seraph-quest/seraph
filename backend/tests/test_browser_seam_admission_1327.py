"""#1327 (ADR-036 §5): the browser seam admits browser work at its admitting commits.

The seam is checked once, as the last step before the commit that admits the
work, inside that commit's transaction where it has one. A refusal consumes
nothing (no root, attempt, lease, lane, approval or staged input) and is
visible; admitted work runs to its end even if the seam closes later, so the
Chromium launch itself is never gated. Nothing here contacts a network: the
browser launchers and provider transports are fakes that record or refuse.
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from config.settings import settings
from src.runtime_plugins.browser_seam import (UNAVAILABLE_CODE, BrowserCapabilityUnavailable, admission_check,
                                              available, browser_seam, require)
from src.runtime_plugins.capability_seams import SeamBlock
from src.runtime_plugins.ownership import BROWSER_DOMAIN
from tests.test_inference_accounting import accounting_db  # noqa: F401 - fixture

_BLOCK = SeamBlock(BROWSER_DOMAIN, "Browser capability", "blocked", "capability_owner_blocked")


def _close() -> None:
    browser_seam.phase, browser_seam.block = "attached", _BLOCK


def _open() -> None:
    browser_seam.phase, browser_seam.block = "unmanaged", None


def _sequence(monkeypatch, *decisions):
    """Answer each seam evaluation in turn (None admits); the last answer repeats."""
    seen: list[int] = []

    def evaluate():
        seen.append(1)
        return decisions[min(len(seen), len(decisions)) - 1]
    monkeypatch.setattr(browser_seam, "evaluate", evaluate)
    return seen


# ------------------------------------------------------------------ the seam module

def test_the_module_decides_through_its_own_seam_object_and_raises_the_typed_refusal():
    assert available() is True
    require()  # an unmanaged seam admits as before
    _close()
    assert available() is False
    with pytest.raises(BrowserCapabilityUnavailable) as refused:
        require()
    assert (refused.value.code, refused.value.reason, refused.value.status_code) == (
        UNAVAILABLE_CODE, "capability_owner_blocked", 503)
    with pytest.raises(KeyError):
        require(lambda block: KeyError(block.reason))
    with pytest.raises(BrowserCapabilityUnavailable):
        asyncio.run(admission_check()(None, None))


# ------------------------------------------------------------------ task roots (WorkBoard, routine leaves)

async def _seed_task(async_db, task_id: str) -> None:
    from src.db.models import Goal, WorkBoardStatus, WorkBoardTask
    from tests.test_browser_task_lifecycle import _digest
    async with async_db() as db:
        db.add(Goal(id="goal-lifecycle", title="Browser seam goal", status="active", revision=1,
                    owner_principal_id="operator-lifecycle", owner_session_id="session-lifecycle"))
        db.add(WorkBoardTask(task_id=task_id, owner_principal_id="operator-lifecycle",
                             owner_session_id="session-lifecycle", goal_id="goal-lifecycle", goal_revision=1,
                             title="Browser seam task", body="seam admission", capability_id="browser.public-task.v1",
                             input_artifact_id=f"artifact-{task_id}", typed_input_ref=f"artifact-{task_id}",
                             typed_input_digest=_digest(), executor_id="browser-task", priority=87,
                             idempotency_scope="browser-task", idempotency_key=task_id,
                             status=WorkBoardStatus.ready, task_revision=7))


@pytest.mark.asyncio
async def test_a_task_root_is_refused_inside_its_admission_insert_and_admitted_once_the_seam_opens(
        async_db, tmp_path, monkeypatch):
    from src.browser.task_runner import BrowserTaskRunner
    from src.db.models import WorkflowRunState
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_browser_task_lifecycle import _run_args

    task_id, attempt_id = "task-seam", "attempt-seam"
    job_id = f"browser-task:{task_id}:{attempt_id}"
    await _seed_task(async_db, task_id)

    def launcher():
        raise AssertionError("admission never launches a browser")
    runner = BrowserTaskRunner(jobs=DurableJobRepository(), browser_launcher=launcher,
                               runtime_controls=lambda **_: True, workspace_root=tmp_path)
    args = _run_args(task_id=task_id, attempt_id=attempt_id, admission_only=True)

    # The one check is the admission insert's last step: every earlier check passed.
    seen = _sequence(monkeypatch, _BLOCK)
    refused = await runner.run(**args)
    assert (refused["status"], refused["durable_status"], refused["reason_code"]) == (
        "blocked", "blocked", UNAVAILABLE_CODE)
    assert seen == [1]
    async with async_db() as db:
        assert (await db.execute(select(WorkflowRunState))).scalars().all() == []

    seen = _sequence(monkeypatch, None)
    admitted = await runner.run(**args)
    assert (admitted["status"], admitted["job_id"]) == ("admitted", job_id) and seen == [1]
    async with async_db() as db:
        assert [row.run_identity for row in (await db.execute(select(WorkflowRunState))).scalars().all()] == [job_id]


@pytest.mark.asyncio
async def test_an_admitted_launch_runs_while_the_seam_is_closed():
    """Admission, not interruption: no Chromium launch asks the seam."""
    from src.browser.task_runner import BrowserTaskRunner, _BrowserLaunchResources
    launched = []

    class _Browser:
        async def new_context(self, **options):
            launched.append(options)
            return SimpleNamespace()
    runner = BrowserTaskRunner(browser_launcher=_Browser)
    resources = _BrowserLaunchResources()
    _close()
    await runner._launch_session(resources)
    assert resources.launch_attempted is True and len(launched) == 1


@pytest.mark.asyncio
async def test_a_pre_claim_fast_fail_blocks_a_board_browser_task_before_any_attempt():
    from src.work_board.dispatcher import WorkBoardDispatcher
    task = SimpleNamespace(capability_id="browser.public-task.v1")
    _close()
    assert await WorkBoardDispatcher._capability_preflight(SimpleNamespace(), task, None, {}) == (
        UNAVAILABLE_CODE, UNAVAILABLE_CODE)


@pytest.mark.asyncio
async def test_a_refused_routine_leaf_is_an_admission_denial_never_an_unknown_effect():
    from src.workflows.job_runtime import DurableJobAdmissionDenied
    from src.workflows.procedure_v2_runtime import ProcedureV2Runtime, ProcedureV2RuntimeError
    parent = {"job_id": "routine-parent", "status": "running", "lease": {"owner": "runner", "fencing_token": 3},
              "deadline_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()}

    class _Jobs:
        async def get_job(self, job_id):
            return parent if job_id == "routine-parent" else None

    async def refused_leaf(**_):
        raise DurableJobAdmissionDenied(UNAVAILABLE_CODE)
    runtime = ProcedureV2Runtime(jobs=_Jobs(), leaf_admitters={"fixture.leaf.v1": refused_leaf})
    with pytest.raises(ProcedureV2RuntimeError) as denied:
        await runtime._admit_child(parent, step={"step_id": "s1", "capability_id": "fixture.leaf.v1"},
                                   descriptor={}, child_id="child-1")
    assert (denied.value.code, denied.value.unknown) == (UNAVAILABLE_CODE, False)


# ------------------------------------------------------------------ downloads

@pytest.mark.asyncio
async def test_a_download_is_refused_inside_its_record_write_and_leaves_the_lane_free(tmp_path):
    from src.browser import downloads as dl
    from src.browser.downloads import DownloadError, DownloadQuarantine
    from src.browser.task_lane import try_acquire_browser_task_lane
    from tests.test_browser_downloads import OWNER, _grant, _transport

    def launcher():
        raise AssertionError("a refused download never launches a browser")
    grant = _grant(["http://127.0.0.1:9/report.csv"])
    quarantine = DownloadQuarantine(tmp_path)
    _close()
    with pytest.raises(DownloadError) as refused:
        await dl.run_download_request(grant, job_id="browser-download-seam", owner=OWNER, workspace_root=tmp_path,
                                      quarantine=quarantine, browser_launcher=launcher, transport=_transport(grant))
    assert refused.value.code == UNAVAILABLE_CODE
    # No request record: the same request key is still unused, and the lane is free.
    assert quarantine.job_record("browser-download-seam", owner=OWNER) is None
    lane = try_acquire_browser_task_lane(tmp_path)
    assert lane is not None
    lane.release()
    from src.api.browser import _DOWNLOAD_STATUS
    assert _DOWNLOAD_STATUS[UNAVAILABLE_CODE] == 503


# ------------------------------------------------------------------ profiled interactions

@pytest.mark.asyncio
async def test_a_profiled_interaction_is_refused_inside_its_admission_insert(db, tmp_path, monkeypatch):
    from src.browser import task_lane
    from src.browser.interaction_contracts import InteractionError
    from src.browser.sessions import ProfiledInteractionSessions
    from src.work_board.repository import WorkBoardRepository

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    far = datetime.now(timezone.utc) + timedelta(hours=1)

    async def stable_root(_db, _owner):
        return SimpleNamespace(absolute_expires_at=far, idle_expires_at=far)

    async def current_goal(*_args, **_kwargs):
        return None
    monkeypatch.setattr(ProfiledInteractionSessions, "_stable_root", staticmethod(stable_root))
    monkeypatch.setattr(WorkBoardRepository, "_validate_goal", staticmethod(current_goal))
    calls: list[str] = []

    class _Jobs:
        async def get_job(self, _job_id):
            return None

        async def admit_job(self, spec, *, admission_authority_check=None):
            calls.append("admit")
            await admission_authority_check(None, None)
            calls.append("inserted")
            return {"revision": 1}

        async def queue_job(self, *args, **kwargs):
            raise AssertionError("a refused open never queues")

    service = ProfiledInteractionSessions(jobs=_Jobs())
    service.started = True
    owner = SimpleNamespace(principal_id="operator-1", session_id="session-1", authenticated_token_hash="h" * 64)
    inputs = SimpleNamespace(request_key=str(uuid.uuid4()), goal_id="goal-1", goal_revision=1,
                             model_dump=lambda: {"profile_id": "httpbin.forms.v1"})
    if task_lane.native_boot_session() is None:
        pytest.skip("this host has no native boot session proof")
    _close()
    with pytest.raises(InteractionError) as refused:
        await service.open(owner, inputs)
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert calls == ["admit"] and service.active == {}
    lane = task_lane.try_acquire_browser_task_lane(tmp_path)
    assert lane is not None
    lane.release()


# ------------------------------------------------------------------ Forgejo (prepare and execute)

@pytest.mark.asyncio
async def test_forgejo_prepare_and_execute_are_refused_inside_their_admitting_writers(accounting_db, monkeypatch):
    from fastapi import FastAPI
    from sqlalchemy import event
    from src.api import auth, forgejo, goals
    from src.auth.middleware import OperatorAuthMiddleware
    from src.browser.forgejo_profile import ForgejoTitleBrowser
    from src.db.models import Goal, WorkflowRunState
    from src.integrations import forgejo_controls
    from src.vault.repository import vault_repository

    contacts: list[str] = []

    class DeniedTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            contacts.append(request.url.path)
            raise AssertionError("fixture forbids every provider contact")
    service = forgejo_controls.ForgejoService(browser=ForgejoTitleBrowser(local_transport=DeniedTransport(),
                                                                         resolver=lambda h, p: ["1.1.1.1"]))
    monkeypatch.setattr(forgejo, "forgejo_service", service)
    root, db_engine, factory = accounting_db
    os.chmod(root, 0o700)
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "forgejo-seam-root")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", "http://localhost:3001")
    monkeypatch.setattr(settings, "operator_auth_cookie_secure", False)
    auth._reset_login_throttle_for_tests()
    writers: set[int] = set()
    seen_in_writer: list[bool] = []

    def begin(connection, cursor, statement, parameters, context, many):
        if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
            writers.add(id(connection))

    def end(connection):
        writers.discard(id(connection))
    event.listen(db_engine.sync_engine, "before_cursor_execute", begin)
    event.listen(db_engine.sync_engine, "commit", end)
    event.listen(db_engine.sync_engine, "rollback", end)
    app = FastAPI()
    app.add_middleware(OperatorAuthMiddleware)
    app.include_router(auth.router, prefix="/api/auth")
    app.include_router(goals.router, prefix="/api")
    app.include_router(forgejo.router, prefix="/api")
    base = "/api/capabilities/forgejo"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"origin": "http://localhost:3001"}) as client:
        assert (await client.post("/api/auth/login", json={"password": "forgejo-seam-root"})).status_code == 200
        goal = (await client.post("/api/goals", json={"title": "Provision a fixed-site adapter"})).json()
        async with factory.accounting_sessions() as session:
            principal = (await session.get(Goal, goal["id"])).owner_principal_id
        await vault_repository.store("forgejo-input", json.dumps({"user_name": "local", "password": "local-fixture-password"}),
                                     owner_principal_id=principal)
        assert (await client.put(base + "/connection", json={"vault_key": "forgejo-input",
                                                             "expected_revision": 0})).status_code == 200
        assert (await client.put(base + "/connection/read-consent", json={
            "expected_revision": 1, "duration_seconds": 900, "read_ack": True})).status_code == 200
        body = {"operation": "provision", "fields": {}, "request_key": str(uuid.uuid4()), "goal_id": goal["id"],
                "goal_revision": goal["revision"], "expected_revision": 1}

        async def run_count() -> int:
            async with factory.accounting_sessions() as session:
                return len((await session.execute(select(WorkflowRunState))).scalars().all())

        def record_writer(block):
            def evaluate():
                seen_in_writer.append(bool(writers))
                return block
            return evaluate

        async def connection_row():
            from src.db.models import ForgejoConnection
            async with factory.accounting_sessions() as session:
                row = await session.scalar(select(ForgejoConnection).where(
                    ForgejoConnection.owner_principal_id == principal))
                return (row.revision, row.form_profiles_revision, row.reviewed_form_profiles_json, row.updated_at)

        # prepare (provision): the write-free entry fast-fail admits; the provision's
        # connection writer (which clears the form profiles) refuses as its last step.
        before = await connection_row()
        decisions = iter([None, _BLOCK])
        monkeypatch.setattr(browser_seam, "evaluate", lambda: (seen_in_writer.append(bool(writers)), next(decisions))[1])
        refused = await client.post(base + "/jobs", json=body)
        assert refused.status_code == 503 and refused.json()["detail"]["code"] == UNAVAILABLE_CODE, refused.text
        assert seen_in_writer == [False, True] and await run_count() == 0
        assert await connection_row() == before

        monkeypatch.setattr(browser_seam, "evaluate", record_writer(None))
        prepared = await client.post(base + "/jobs", json={**body, "request_key": str(uuid.uuid4())})
        assert prepared.status_code == 200, prepared.text
        job = prepared.json()
        packet = {"expected_revision": job["revision"], "fencing_token": job["lease"]["fencing_token"]}

        # execute: refused inside the writer that journals the execution request.
        seen_in_writer.clear()
        monkeypatch.setattr(browser_seam, "evaluate", record_writer(_BLOCK))
        refused = await client.post(base + "/jobs/" + job["job_id"] + "/execute", json=packet)
        assert refused.status_code == 503 and refused.json()["detail"]["code"] == UNAVAILABLE_CODE, refused.text
        assert seen_in_writer == [True]
        held = (await client.get(base + "/jobs/" + job["job_id"])).json()
        assert (held["status"], held["attempt_count"], held["revision"]) == ("accepted", 0, job["revision"])
        assert "execution_request" not in held["forgejo"] and contacts == []

        # The same job is admitted once the seam opens; it then reaches the provider boundary.
        monkeypatch.setattr(browser_seam, "evaluate", record_writer(None))
        with pytest.raises(AssertionError, match="forbids every provider contact"):
            await client.post(base + "/jobs/" + job["job_id"] + "/execute", json=packet)
        assert contacts


# ------------------------------------------------------------------ the browse tools

def _principal():
    from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
    return TrustPrincipal(principal_id="operator:test", principal_type=PrincipalType.OPERATOR,
                          grants=(AuthorityGrant.CAPABILITY_EXECUTE,), session_id="s1")


@pytest.fixture
def browse(monkeypatch):
    """No real browser: the site policy admits and each browse is recorded."""
    from src.security.site_policy import SiteAccessDecision
    from src.tools import browser_tool
    runs: list[str] = []
    monkeypatch.setattr(browser_tool, "evaluate_site_access",
                        lambda *a, **k: SiteAccessDecision(allowed=True, hostname="example.com"))
    monkeypatch.setattr(browser_tool, "_run_browse_sync", lambda url, action: runs.append(url) or "page text")
    return runs


async def _approval_status(approval_id: str) -> str:
    from src.db.engine import get_session
    from src.db.models import ApprovalRequest
    async with get_session() as session:
        return (await session.execute(select(ApprovalRequest.status).where(
            ApprovalRequest.id == approval_id))).scalar_one()


async def _blocked_events():
    from src.audit.repository import audit_repository
    return [item for item in await audit_repository.list_events(limit=10)
            if item["event_type"] == "integration_blocked"]


@pytest.mark.usefixtures("db")
def test_an_authority_wrapped_browse_is_admitted_at_the_wrapper_and_a_refusal_is_audited(browse):
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.tools.approval import AuthorityTool
    from src.tools.browser_tool import browse_webpage
    wrapped = AuthorityTool(browse_webpage)
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        _close()
        with pytest.raises(BrowserCapabilityUnavailable):
            wrapped(url="https://example.com/refused")
        assert browse == []
        events = asyncio.run(_blocked_events())
        assert events and events[0]["details"]["error"] == "capability_owner_blocked"
        _open()
        assert wrapped(url="https://example.com/admitted") == "page text"
        assert browse == ["https://example.com/admitted"]
    finally:
        reset_runtime_context(tokens)


@pytest.mark.usefixtures("db")
def test_an_approved_browse_refused_inside_the_consume_transaction_keeps_its_approval(browse):
    from src.approval.exceptions import ApprovalRequired
    from src.approval.repository import approval_repository
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.tools.approval import wrap_tools_with_forced_approval
    from src.tools.browser_tool import browse_webpage
    wrapped = wrap_tools_with_forced_approval([browse_webpage])[0]
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        with pytest.raises(ApprovalRequired) as pending:
            wrapped(url="https://example.com/docs")
        approval_id = pending.value.approval_id
        assert asyncio.run(approval_repository.resolve(approval_id, "approved")) is not None
        _close()
        with pytest.raises(BrowserCapabilityUnavailable):
            wrapped(url="https://example.com/docs")
        assert asyncio.run(_approval_status(approval_id)) == "approved" and browse == []
        # The refusal is audited once the consuming writer rolled back.
        events = asyncio.run(_blocked_events())
        assert [item["details"]["error"] for item in events] == ["capability_owner_blocked"]
        assert events[0]["details"]["hostname"] == "example.com"
        _open()
        assert wrapped(url="https://example.com/docs") == "page text"
        assert asyncio.run(_approval_status(approval_id)) == "consumed" and browse == ["https://example.com/docs"]
    finally:
        reset_runtime_context(tokens)


@pytest.mark.usefixtures("db")
def test_an_admitted_browse_is_checked_once_and_runs_after_the_seam_closes(browse, monkeypatch):
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.tools.approval import AuthorityTool
    from src.tools.browser_tool import browse_webpage
    wrapped = AuthorityTool(browse_webpage)
    tokens = set_runtime_context("s1", "off", trust_principal=_principal())
    try:
        seen = _sequence(monkeypatch, None, _BLOCK)
        assert wrapped(url="https://example.com/docs") == "page text"
        assert seen == [1] and browse == ["https://example.com/docs"]
        # The admission is spent with its invocation: a direct call asks the seam again.
        assert browse_webpage("https://example.com/next") == (
            "Error: browser capability is unavailable (capability_owner_blocked).")
        assert seen == [1, 1] and browse == ["https://example.com/docs"]
    finally:
        reset_runtime_context(tokens)


def test_browser_session_admits_only_the_actions_that_start_a_browser():
    from src.tools.browser_session_tool import browser_session
    hook = browser_session.get_capability_admission
    assert hook({"action": "list"}) is None and hook({"action": "close", "session_id": "x"}) is None
    assert callable(hook({"action": "open", "url": "https://example.com"}))
    assert callable(hook({"action": "snapshot", "session_id": "x"}))


# ------------------------------------------------------------------ admitted work and configuration

def test_admitted_forgejo_and_moltbook_work_needs_only_production_acceptance():
    from src.browser.forgejo_issue_title import ForgejoError
    from src.browser.forgejo_profile import ForgejoTitleBrowser
    from src.browser.moltbook_private_read import MoltbookPrivateBrowserReader
    from src.integrations.moltbook import MoltbookError
    forgejo = ForgejoTitleBrowser(local_transport=object())
    moltbook = MoltbookPrivateBrowserReader(local_transport=object())
    _close()
    forgejo.require_production(), moltbook.require_production()  # never asks the seam
    with pytest.raises(ForgejoError):
        forgejo.require_available()
    with pytest.raises(MoltbookError):
        moltbook.require_available()
    with pytest.raises(ForgejoError) as blocked:
        ForgejoTitleBrowser().require_production()
    assert blocked.value.reason == "forgejo_production_acceptance_required"


def test_the_seam_module_docstring_names_every_admission_point():
    from src.runtime_plugins import browser_seam as module
    doc = module.__doc__
    for point in ("BrowserTaskRunner._admit", "ProfiledInteractionSessions.open", "run_download_request",
                  "get_capability_admission", "hold_native_claim", "_capability_preflight"):
        assert point in doc, point
    assert Path(module.__file__).exists()

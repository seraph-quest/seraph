"""#1333: the mail capability seam ``seraph.mail.v1``.

The domain row and its additive optional-domain introduction, its bundle and
proof-gated boot cutover (#1211), the inventory mapping, the shared capability-seam
activation rules and every admission point: a closed seam refuses new mail
work at (or inside) its admitting commit, before any job, lease, approval use,
send-once intent or Gmail contact, answers its routes with the shared typed
503, and degrades nothing else. Provider HTTP is always an intercepted fake.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlmodel import SQLModel

from src.db.models import RuntimeCompositionState, WorkflowRunState
from src.integrations.gmail_read import GmailReadError
from src.runtime_plugins import inventory, mail_seam as seam_module
from src.runtime_plugins.capability_seams import CapabilitySeam, seam, seam_for_path
from src.runtime_plugins.cutover import PROOF_GATED_DOMAINS, cutover_manifest
from src.runtime_plugins.mail_seam import (ADAPTER_OPERATIONS, EXEMPT_ROUTES, PROVIDER_ROLES, ROUTE_PREFIXES,
                                           UNAVAILABLE_CODE, mail_seam)
from src.runtime_plugins.ownership import (CAPABILITY_SEAM_DOMAINS, DOMAIN_PROVIDERS, DOMAINS, MAIL_DOMAIN,
                                           OPTIONAL_DOMAIN_INTRODUCTIONS, OPTIONAL_DOMAINS, PRE_OPTIONAL_DOMAINS,
                                           introduce_optional_domains_sync, legacy_composition_digest)
from src.runtime_plugins.profiles import BUNDLES, PROFILES
from src.runtime_plugins.trust import COACH_DOMAIN
from src.runtime_plugins.trust import DOMAIN_BUNDLES, is_pinned_domain
from tests.test_inference_accounting import accounting_db  # noqa: F401 - fixture
from tests.test_research_native_vertical import real_auth  # noqa: F401 - fixture

BUNDLE = "seraph-capabilities"
MAIL_ROWS = {
    *(f"src.integrations.mail_reply_runtime:{name}" for name in (
        "actual_source", "execute", "observe", "paired_account", "reserve_private", "snapshot", "run_owned")),
    "src.integrations.gmail_controls:_run_mail_source_control",
    "src.integrations.gmail_controls:finish_in_thread",
    "src.integrations.gmail_controls:finish",
}


def _new_seam() -> CapabilitySeam:
    """An unregistered seam of the same shape as the process one (the registry rejects a duplicate)."""
    return CapabilitySeam(MAIL_DOMAIN, capability="Mail capability", route_prefixes=ROUTE_PREFIXES,
                          exempt_routes=EXEMPT_ROUTES)


# ------------------------------------------------------------------ tables

def test_the_mail_row_is_an_optional_capability_seam_in_the_capabilities_bundle():
    # Appended after the MCP seam; only the later #1334 calendar, #1335 GitHub and #1309 connectors seams follow (the order is additive).
    from src.runtime_plugins.ownership import CALENDAR_DOMAIN, CONNECTORS_DOMAIN, GITHUB_DOMAIN
    assert OPTIONAL_DOMAIN_INTRODUCTIONS[MAIL_DOMAIN] == "1333"
    assert OPTIONAL_DOMAINS[-5:] == (MAIL_DOMAIN, CALENDAR_DOMAIN, GITHUB_DOMAIN, CONNECTORS_DOMAIN, COACH_DOMAIN)
    assert MAIL_DOMAIN in CAPABILITY_SEAM_DOMAINS and DOMAINS == (*PRE_OPTIONAL_DOMAINS, *OPTIONAL_DOMAINS)
    assert DOMAIN_BUNDLES[MAIL_DOMAIN] == BUNDLE == mail_seam.bundle
    assert seam(MAIL_DOMAIN) is mail_seam
    assert seam_for_path("/api/capabilities/mail/messages/scan") is mail_seam
    assert seam_for_path("/api/capabilities/mailbox") is None
    assert seam_for_path("/api/capabilities/calendar/x") is not mail_seam  # the #1334 calendar seam serves it
    assert MAIL_DOMAIN in next(bundle for bundle in BUNDLES if bundle.name == BUNDLE).domains
    assert not is_pinned_domain(MAIL_DOMAIN) and DOMAIN_PROVIDERS[MAIL_DOMAIN] == "python"
    assert set(PROVIDER_ROLES) == {"read", "reply"}
    assert ADAPTER_OPERATIONS == {"gmail.read_message", "gmail.send_reviewed_reply"}
    assert all(BUNDLE in profile.bundles for profile in PROFILES.values())


def test_boot_cuts_the_seam_over_only_on_its_proof_and_it_needs_no_other_domain():
    entry = next(item for item in cutover_manifest() if item.domain == MAIL_DOMAIN)
    assert entry.prerequisites == ()
    assert MAIL_DOMAIN in PROOF_GATED_DOMAINS  # #1211: boot cuts it over on its own proof
    assert not any(MAIL_DOMAIN in item.prerequisites for item in cutover_manifest())


def test_every_mail_inventory_row_has_the_seam_as_its_owner_and_no_gap_is_left():
    owned = {row.key for row in inventory.OWNERS if row.domain == MAIL_DOMAIN}
    assert MAIL_ROWS <= owned
    assert {key for key in owned if "_full_services" in key} == {
        f"src.runtime_plugins.application:_full_services[step=mail_seam.{step}]" for step in ("begin", "attach", "detach")}
    assert all(row.bundle == BUNDLE and row.provider == "python" and not row.required
               for row in inventory.OWNERS if row.domain == MAIL_DOMAIN)
    assert not any(row.target == MAIL_DOMAIN for row in inventory.GAPS)
    assert MAIL_DOMAIN not in inventory.PLANNED_SEAMS and "#1333" not in inventory.GAP_OWNERS
    for row in (*inventory.OWNERS, *inventory.GAPS):
        if row.key.startswith(("src.integrations.mail_reply_runtime:", "src.integrations.gmail_controls:")):
            assert isinstance(row, inventory.Owner) and row.domain == MAIL_DOMAIN, row.key


def test_every_mail_route_is_classified_gated_or_exempt():
    from src.api.mail import router
    gated = {("POST", "/api/capabilities/mail/connections/{connection_id}/verify"),
             ("POST", "/api/capabilities/mail/labels/refresh"),
             ("POST", "/api/capabilities/mail/messages/scan"),
             ("POST", "/api/capabilities/mail/messages/{message_binding_id}/read"),
             ("POST", "/api/capabilities/mail/reply-profiles/verify-pair"),
             ("POST", "/api/capabilities/mail/reply-sends/preview"),
             ("POST", "/api/capabilities/mail/reply-sends/{job_id}/execute"),
             ("POST", "/api/capabilities/mail/reply-sends/{job_id}/cordis-execute"),
             ("POST", "/api/capabilities/mail/reply-sends/{job_id}/observe")}
    seen = set()
    for route in router.routes:
        path = "/api" + route.path
        concrete = path.replace("{", "x").replace("}", "")
        for method in route.methods:
            assert mail_seam.serves(concrete), path
            seen.add((method, path))
            assert mail_seam.exempt(method, concrete) == ((method, path) not in gated), (method, path)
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


def test_an_install_with_the_other_optional_rows_gains_one_audited_mail_row_once(tmp_path):
    base = (*PRE_OPTIONAL_DOMAINS, *(domain for domain in OPTIONAL_DOMAINS if domain != MAIL_DOMAIN))
    engine = _sync_db(tmp_path / "pre.db", base)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 4 "
                                "WHERE runtime_domain = 'seraph.memory.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == [MAIL_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
            "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert set(rows) == set(DOMAINS)
    assert rows[MAIL_DOMAIN] == ("legacy", 1, legacy_composition_digest(MAIL_DOMAIN), "ready", None, "python")
    assert {row[0]: tuple(row[1:]) for row in before} == {domain: rows[domain] for domain in base}
    assert [(item["runtime_domain"], item["introduced_by"], item["optional"]) for item in events] == [
        (MAIL_DOMAIN, "1333", True)]


def test_an_install_with_only_the_mail_row_gains_the_others_and_keeps_it(tmp_path):
    engine = _sync_db(tmp_path / "only-mail.db", (*PRE_OPTIONAL_DOMAINS, MAIL_DOMAIN))
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 3 WHERE runtime_domain = :d"),
                           {"d": MAIL_DOMAIN})
    others = [domain for domain in OPTIONAL_DOMAINS if domain != MAIL_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == others
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        epoch = connection.execute(text("SELECT epoch FROM runtime_composition_states WHERE runtime_domain = :d"),
                                   {"d": MAIL_DOMAIN}).scalar_one()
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
            RuntimeCompositionState.runtime_domain == MAIL_DOMAIN).values(**values))


@pytest.mark.asyncio
async def test_an_unattached_seam_admits_as_before(db):
    assert _new_seam().evaluate() is None
    assert mail_seam.phase == "unmanaged" and seam_module.available()
    seam_module.require()
    seam_module.require_native()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["blocked", "draining"])
async def test_a_non_ready_owner_refuses_with_the_typed_503_and_a_ready_one_reopens(db, state):
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.dispatch import NativeServiceBlocked
    await _seed()
    await _set_row(state=state, epoch=2)
    await mail_seam.attach(cordis_host, bundles=None, audit=False)
    with pytest.raises(GmailReadError) as refused:
        seam_module.require()
    assert (refused.value.code, refused.value.status_code, refused.value.recovery_action) == (
        UNAVAILABLE_CODE, 503, "finish_owner_transition")
    assert refused.value.extra == {"domain": MAIL_DOMAIN, "state": state, "reason": f"capability_owner_{state}"}
    with pytest.raises(NativeServiceBlocked) as native:
        seam_module.require_native()
    assert native.value.reason_code == UNAVAILABLE_CODE
    await _set_row(state="ready", epoch=3)
    assert (await mail_seam.refresh())["state"] == "active" and seam_module.available()


@pytest.mark.asyncio
async def test_a_cordis_owner_admits_only_while_the_child_proves_its_plugin(db):
    from tests.test_cordis_services_core import _boot_host
    await _seed()
    await _set_row(owner_kind="cordis", epoch=2, composition_digest="d" * 64)
    host = _boot_host({MAIL_DOMAIN: "d" * 64})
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
    item = _new_seam()
    status = await item.attach(cordis_host, bundles=("seraph-trust", "seraph-domains"), audit=False)
    assert (status["state"], status["reason"]) == ("blocked", "capability_bundle_not_selected")


# ------------------------------------------------------------------ routes

@pytest.mark.asyncio
async def test_a_blocked_seam_answers_execution_routes_with_503_and_keeps_the_rest(client, db):
    await _seed()
    seams = (await client.get("/api/runtime/status")).json()["capability_runtime"]["seams"]
    status = next(item for item in seams if item["domain"] == MAIL_DOMAIN)
    assert (status["phase"], status["state"], status["roles"]) == ("attached", "active", ["read", "reply"])
    await _set_row(state="blocked", epoch=2)
    await mail_seam.refresh()
    for path in ("connections/c1/verify", "labels/refresh", "messages/scan", "messages/m1/read",
                 "reply-profiles/verify-pair", "reply-sends/preview", "reply-sends/j1/execute",
                 "reply-sends/j1/cordis-execute", "reply-sends/j1/observe"):
        response = await client.post("/api/capabilities/mail/" + path, json={})
        assert response.status_code == 503, path
        detail = response.json()["detail"]
        assert (detail["code"], detail["domain"], detail["recovery_action"]) == (
            "capability_owner_blocked", MAIL_DOMAIN, "finish_owner_transition"), path
    for method, path in (("GET", "connections"), ("GET", "reply-sends/j1"), ("POST", "reply-sends/j1/cancel"),
                         ("POST", "reply-sends/j1/decision"), ("POST", "read-consents/c1/revoke"),
                         ("DELETE", "connections/c1")):
        response = await client.request(method, "/api/capabilities/mail/" + path)
        assert not (response.status_code == 503 and MAIL_DOMAIN in response.text), (method, path)
    # Nothing else degrades: the seam is optional.
    assert (await client.get("/api/tools")).status_code == 200


# ------------------------------------------------------------------ source reads

def _source_request(uuid="seam-read"):
    from src.integrations.gmail_controls import MailSourceRequest
    return MailSourceRequest(operation="mail_test_control", owner_principal_id="principal-1",
                             owner_session_id="session-1", connection_id="connection-1", connection_revision=1,
                             request_uuid=uuid, request_digest="sha256:" + uuid)


async def _jobs():
    from src.db.engine import get_session
    async with get_session() as session:
        return (await session.execute(select(WorkflowRunState))).scalars().all()


@pytest.mark.asyncio
async def test_a_source_read_refused_inside_its_admission_insert_leaves_no_job_and_no_contact(
        db, monkeypatch, tmp_path):
    """The seam closes during the admission transaction (at its last await before the
    insert): the refusal comes from inside it, so no job row, lease or intent exists."""
    from config.settings import settings
    from src.integrations.gmail_controls import run_mail_source_control
    from src.memory import evidence_dependencies
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    calls = []

    async def execute(_lease):
        calls.append(_lease)
        return {"status": "ok", "memory_status": "no_learning"}

    real = evidence_dependencies.recheck_run_dependencies
    inside = []

    async def closing(db_session, run, dependencies):
        await real(db_session, run, dependencies)
        inside.append(db_session.in_transaction())
        mail_seam.begin()  # the seam closes while the admitting insert is open
    monkeypatch.setattr(evidence_dependencies, "recheck_run_dependencies", closing)
    with pytest.raises(GmailReadError) as refused:
        await run_mail_source_control(_source_request(), execute)
    assert (refused.value.code, refused.value.status_code) == (UNAVAILABLE_CODE, 503)
    assert inside == [True] and calls == [] and await _jobs() == []


@pytest.mark.asyncio
async def test_a_source_read_is_admitted_while_open_and_replays_while_closed(db, monkeypatch, tmp_path):
    from config.settings import settings
    from src.integrations.gmail_controls import run_mail_source_control
    from src.runtime_plugins.bridge import cordis_host
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    await _seed()
    await mail_seam.attach(cordis_host, bundles=None, audit=False)
    calls = []

    async def execute(_lease):
        calls.append(_lease)
        return {"status": "ok", "memory_status": "no_learning"}
    first = await run_mail_source_control(_source_request(), execute)
    # A closed seam still answers the exact replay of admitted work (no new contact) ...
    mail_seam.begin()
    assert await run_mail_source_control(_source_request(), execute) == first and len(calls) == 1
    # ... refuses a new one before any job ...
    with pytest.raises(GmailReadError):
        await run_mail_source_control(_source_request("seam-read-2"), execute)
    assert len(await _jobs()) == 1
    # ... and work admitted by its caller's own commit (a Cordis governed intent) runs.
    await run_mail_source_control(_source_request("seam-read-3"), execute, seam_admitted=True)
    assert len(calls) == 2


# ------------------------------------------------------------------ reply identity

@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_a_closed_seam_refuses_pair_verification_before_any_job_or_contact(async_db, monkeypatch, tmp_path):
    from src.integrations import mail_reply_runtime as runtime
    from src.integrations.gmail_send import READ_SERVICE, SEND_SERVICE
    from tests.test_mail_reply_send_native import boundary, native_setup
    operator = await native_setup(async_db, monkeypatch, tmp_path)
    calls = []
    mail_seam.begin()
    with pytest.raises(GmailReadError) as refused:
        await runtime.verify_pair(operator, request_uuid="pair-closed", goal_id="reply-current-goal",
                                  goal_revision=1, read_connection_id=READ_SERVICE, send_connection_id=SEND_SERVICE,
                                  **boundary(calls))
    assert refused.value.code == UNAVAILABLE_CODE and calls == []
    async with async_db() as session:
        assert (await session.execute(select(WorkflowRunState))).scalars().all() == []


# ------------------------------------------------------------------ the send

async def _reply_state(factory, job_id):
    from src.db.models import ApprovalRequest
    async with factory.accounting_sessions() as session:
        run = await session.scalar(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id))
        checkpoint = json.loads(run.checkpoint_context_json)
        approval = await session.get(ApprovalRequest, checkpoint["preview"]["approval_id"])
        return run.status, json.loads(run.effect_receipts_json), "intent" in checkpoint, approval.status


def _sends(google):
    return [call for call in google.calls if call[1].endswith("/messages/send")]


@pytest.mark.asyncio
@pytest.mark.openrouter_legacy  # the shared operator flow drafts over the intercepted historical route
async def test_a_closed_seam_refuses_the_send_at_entry_and_leaves_it_paused_and_approved(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    from tests.test_mail_reply_operator_vertical import prepared_flow
    client, post, google, _models, preview, _body, _owner = await prepared_flow(accounting_db, real_auth, monkeypatch)
    factory = accounting_db[2]
    try:
        contacts = len(google.calls)
        mail_seam.begin()
        response = await client.post("/api/capabilities/mail/reply-sends/" + preview["job_id"] + "/execute", json={})
        assert response.status_code == 503, response.text
        detail = response.json()["detail"]
        assert (detail["code"], detail["domain"]) == (UNAVAILABLE_CODE, MAIL_DOMAIN)
        # No lease, contact, approval use or intent: the reply still awaits its send.
        assert len(google.calls) == contacts
        assert await _reply_state(factory, preview["job_id"]) == ("paused", [], False, "approved")
        # Once the seam is active again the same approved reply sends exactly once.
        from src.runtime_plugins.bridge import cordis_host
        assert (await mail_seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"
        sent = await post("reply-sends/" + preview["job_id"] + "/execute", {})
        assert sent["outcome"] == "verified_in_sender_sent_mailbox" and len(_sends(google)) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.openrouter_legacy  # the shared operator flow drafts over the intercepted historical route
async def test_a_seam_closed_inside_the_admitting_queue_transition_leaves_the_reply_untouched(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    """The send attempt's admission is its paused -> queued transition. A seam that
    closes inside that writer (at its last await) refuses it: the reply stays
    paused, its approval approved, with no lease, attempt or contact."""
    from src.workflows import job_runtime
    from tests.test_mail_reply_operator_vertical import prepared_flow
    client, _post, google, _models, preview, _body, _owner = await prepared_flow(accounting_db, real_auth, monkeypatch)
    factory = accounting_db[2]
    async with factory.accounting_sessions() as session:
        before = await session.scalar(select(WorkflowRunState).where(
            WorkflowRunState.run_identity == preview["job_id"]))
        before = (before.revision, before.attempt_count, before.fencing_token)
    real = job_runtime._verify_native_child_sql_scope
    inside = []

    async def closing(db_session, run):
        await real(db_session, run)
        if run.run_identity == preview["job_id"]:
            inside.append((db_session.in_transaction(), run.status))
            mail_seam.begin()  # the seam closes while the admitting writer is open
    monkeypatch.setattr(job_runtime, "_verify_native_child_sql_scope", closing)
    try:
        contacts = len(google.calls)
        response = await client.post("/api/capabilities/mail/reply-sends/" + preview["job_id"] + "/execute", json={})
        assert response.status_code == 503 and response.json()["detail"]["code"] == UNAVAILABLE_CODE, response.text
        assert inside == [(True, "paused")]
        assert await _reply_state(factory, preview["job_id"]) == ("paused", [], False, "approved")
        async with factory.accounting_sessions() as session:
            run = await session.scalar(select(WorkflowRunState).where(
                WorkflowRunState.run_identity == preview["job_id"]))
            assert (run.revision, run.attempt_count, run.fencing_token) == before
            assert run.lease_owner is None and run.lease_expires_at is None
        assert len(google.calls) == contacts and _sends(google) == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.openrouter_legacy  # the shared operator flow drafts over the intercepted historical route
async def test_a_seam_closed_during_the_pre_send_reads_still_sends_exactly_once(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    """Admitted work runs to the end: the seam closes after the queue transition (here
    as the send-once intent writer opens, after every pre-send read), and the same
    attempt still consumes the approval, sends once and verifies it."""
    from src.integrations import mail_reply_runtime
    from tests.test_mail_reply_operator_vertical import prepared_flow
    client, _post, google, _models, preview, _body, _owner = await prepared_flow(accounting_db, real_auth, monkeypatch)
    factory = accounting_db[2]
    real = mail_reply_runtime.claim_intent
    closed = []

    async def closing(db_session, *args, **kwargs):
        mail_seam.begin()
        closed.append(seam_module.available())
        return await real(db_session, *args, **kwargs)
    monkeypatch.setattr(mail_reply_runtime, "claim_intent", closing)
    try:
        response = await client.post("/api/capabilities/mail/reply-sends/" + preview["job_id"] + "/execute", json={})
        assert response.status_code == 200, response.text
        assert response.json()["outcome"] == "verified_in_sender_sent_mailbox" and closed == [False]
        status, effects, intent, approval = await _reply_state(factory, preview["job_id"])
        assert (status, intent, approval) == ("succeeded", True, "consumed")
        assert len(effects) == 1 and effects[0]["status"] == "succeeded"
        assert len(_sends(google)) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.openrouter_legacy  # the shared operator flow drafts over the intercepted historical route
async def test_a_send_admitted_by_its_caller_runs_with_the_seam_closed(accounting_db, real_auth, monkeypatch):  # noqa: F811
    """``seam_admitted=True`` (the Cordis governed job already admitted it) is never re-decided."""
    from config.settings import settings
    from src.auth.service import authenticate_token
    from src.integrations import mail_reply_runtime as runtime
    from tests.test_mail_reply_operator_vertical import prepared_flow
    client, _post, google, _models, preview, _body, _owner = await prepared_flow(accounting_db, real_auth, monkeypatch)
    try:
        operator = await authenticate_token(client.cookies.get(settings.operator_auth_cookie_name))
        mail_seam.begin()
        with pytest.raises(GmailReadError):
            await runtime.execute(operator, preview["job_id"])  # not admitted: refused, nothing written
        assert _sends(google) == []
        sent = await runtime.execute(operator, preview["job_id"], seam_admitted=True)
        assert sent["outcome"] == "verified_in_sender_sent_mailbox" and len(_sends(google)) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.openrouter_legacy  # the shared operator flow drafts over the intercepted historical route
async def test_a_generic_resume_never_queues_an_approved_reply_around_the_seam(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    """#1386 (parity with #1335): the generic typed workflow control refuses a reply send,
    and the job ledger refuses its paused -> queued transition from any caller without a
    seam-aware ``queue_authority_check``. The reply stays paused, its approval approved,
    with no lease, attempt or contact; the real ``execute`` still sends it once after."""
    from fastapi import HTTPException
    from src.api import workflows
    from src.integrations.mail_reply_send import SEND_KIND
    from src.workflows.job_runtime import (SEAM_ADMITTED_SEND_KINDS, DurableJobTransitionError,
                                           durable_job_repository)
    from tests.test_mail_reply_operator_vertical import prepared_flow
    assert SEND_KIND in SEAM_ADMITTED_SEND_KINDS
    client, post, google, _models, preview, _body, _owner = await prepared_flow(accounting_db, real_auth, monkeypatch)
    factory = accounting_db[2]
    job_id = preview["job_id"]

    async def row():
        async with factory.accounting_sessions() as session:
            run = await session.scalar(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id))
            return (run.status, run.revision, run.attempt_count, run.fencing_token, run.lease_owner,
                    run.lease_expires_at)
    try:
        contacts = len(google.calls)
        before = await row()
        current = await durable_job_repository.get_job(job_id)
        for action in ("resume", "retry", "pause", "revoke"):
            with pytest.raises(HTTPException) as refused:
                await workflows._control_typed_workflow_run(
                    run_identity=job_id, action=action, run={}, principal_id=current["owner"]["principal_id"],
                    session_id=current["operator_session_id"], operator_context={})
            assert (refused.value.status_code, refused.value.detail) == (409, "mail_reply_send_controls_required")
        with pytest.raises(DurableJobTransitionError, match="capability admission"):
            await durable_job_repository.resume_job(job_id, expected_revision=current["revision"])
        with pytest.raises(DurableJobTransitionError, match="capability admission"):
            await durable_job_repository.queue_job(job_id, expected_state="paused",
                                                   expected_revision=current["revision"])
        assert await row() == before and before[0] == "paused" and before[4] is None
        assert await _reply_state(factory, job_id) == ("paused", [], False, "approved")
        assert len(google.calls) == contacts and _sends(google) == []
        # The seam-aware owner is unaffected: the same approved reply sends exactly once.
        sent = await post("reply-sends/" + job_id + "/execute", {})
        assert sent["outcome"] == "verified_in_sender_sent_mailbox" and len(_sends(google)) == 1
    finally:
        await client.aclose()


# ------------------------------------------------------------------ Cordis bound adapters

def _cordis():
    from tests.cordis_research import needs_cordis
    return needs_cordis


@_cordis()
@pytest.mark.asyncio
async def test_a_closed_seam_refuses_a_cordis_gmail_read_before_any_governed_job(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    from src.runtime_plugins.dispatch import NativeServiceBlocked
    from src.runtime_plugins.governed_services import execute_native_connection_operation
    from tests.test_cordis_bound_adapters import _governed, _read_arguments, mail_env
    async with mail_env(accounting_db, real_auth, monkeypatch, until="draft") as env:
        before, jobs = len(env["google"].calls), len(await _governed(env["jobs"]))
        mail_seam.begin()
        with pytest.raises(NativeServiceBlocked) as refused:
            await execute_native_connection_operation(operator=env["operator"], operation="gmail.read_message",
                                                      arguments=_read_arguments(env), idempotency_key="seam-closed")
        assert refused.value.reason_code == UNAVAILABLE_CODE
        assert len(env["google"].calls) == before and len(await _governed(env["jobs"])) == jobs
        assert env["frames"] == []


@_cordis()
@pytest.mark.asyncio
async def test_a_seam_closed_inside_the_governed_admission_insert_leaves_no_job(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    from src.memory import evidence_dependencies
    from src.runtime_plugins.dispatch import NativeServiceBlocked
    from src.runtime_plugins.governed_services import execute_native_connection_operation
    from tests.test_cordis_bound_adapters import _governed, _read_arguments, mail_env
    async with mail_env(accounting_db, real_auth, monkeypatch, until="draft") as env:
        before, jobs = len(env["google"].calls), len(await _governed(env["jobs"]))
        real = evidence_dependencies.recheck_run_dependencies

        async def closing(db_session, run, dependencies):
            await real(db_session, run, dependencies)
            mail_seam.begin()  # closes while the governed admission insert is open
        monkeypatch.setattr(evidence_dependencies, "recheck_run_dependencies", closing)
        with pytest.raises(NativeServiceBlocked) as refused:
            await execute_native_connection_operation(operator=env["operator"], operation="gmail.read_message",
                                                      arguments=_read_arguments(env), idempotency_key="seam-insert")
        assert refused.value.reason_code == UNAVAILABLE_CODE
        assert len(env["google"].calls) == before and len(await _governed(env["jobs"])) == jobs
        assert env["frames"] == []


@_cordis()
@pytest.mark.asyncio
async def test_an_admitted_cordis_read_runs_to_the_end_after_the_seam_closes(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    from src.runtime_plugins.governed_services import execute_native_connection_operation
    from tests.test_cordis_bound_adapters import _gmail_gets, _governed, _read_arguments, mail_env

    async def close(_frame):
        mail_seam.begin()  # the child calls back after the governed job was admitted
    async with mail_env(accounting_db, real_auth, monkeypatch, hook=close, until="draft") as env:
        before = len(_gmail_gets(env["google"]))
        done = await execute_native_connection_operation(operator=env["operator"], operation="gmail.read_message",
                                                         arguments=_read_arguments(env), idempotency_key="seam-late")
        assert not seam_module.available()
        assert done["job"]["status"] == "succeeded" and len(_gmail_gets(env["google"])) == before + 1
        [run] = [item for item in await _governed(env["jobs"]) if item.run_identity == done["job"]["job_id"]]
        assert json.loads(run.checkpoint_context_json)["result"]["outcome"]["item_count"] == 1


@_cordis()
@pytest.mark.asyncio
async def test_an_admitted_cordis_send_runs_to_the_end_and_sends_once_after_the_seam_closes(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    from tests.test_cordis_bound_adapters import mail_env

    async def close(_frame):
        mail_seam.begin()  # after the governed admission, before the inner owner runs
    async with mail_env(accounting_db, real_auth, monkeypatch, hook=close) as env:
        client, google, preview = env["client"], env["google"], env["preview"]
        response = await client.post("/api/capabilities/mail/reply-sends/" + preview["job_id"] + "/cordis-execute",
                                     json={"decision": "approved",
                                           "expected_digest": preview["preview"]["decision_digest"]})
        assert response.status_code == 200, response.text
        assert not seam_module.available()
        sent = response.json()
        assert sent["job"]["status"] == "succeeded" and sent["result"]["outcome"] == "verified_in_sender_sent_mailbox"
        assert len(_sends(google)) == 1


@_cordis()
@pytest.mark.asyncio
async def test_the_cordis_send_route_refuses_before_recording_any_decision(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    # The mail_env app mounts the route without the seam middleware, so this reaches
    # the route's own fast-fail: nothing is approved, nothing is sent.
    from tests.test_cordis_bound_adapters import mail_env
    async with mail_env(accounting_db, real_auth, monkeypatch) as env:
        client, google, preview = env["client"], env["google"], env["preview"]
        mail_seam.begin()
        response = await client.post("/api/capabilities/mail/reply-sends/" + preview["job_id"] + "/cordis-execute",
                                     json={"decision": "approved",
                                           "expected_digest": preview["preview"]["decision_digest"]})
        assert response.status_code == 503 and response.json()["detail"]["code"] == UNAVAILABLE_CODE
        reply = await client.get("/api/capabilities/mail/reply-sends/" + preview["job_id"])
        assert reply.json()["status"] == "paused" and reply.json()["preview"]["approval_status"] == "pending"
        assert _sends(google) == []

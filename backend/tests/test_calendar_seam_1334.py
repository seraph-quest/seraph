"""#1334: the calendar capability seam ``seraph.calendar.v1``.

The domain row and its additive optional-domain introduction, its bundle and
proof-gated boot cutover (#1211), the inventory mapping, the shared capability-seam
activation rules and every admission point: a closed seam refuses new
Calendar work at (or inside) its admitting commit, before any job, lease,
approval use, write-once intent or Google contact, answers its routes with the
shared typed 503, and degrades nothing else. Provider HTTP is always an
intercepted fake.
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlmodel import SQLModel

from src.db.models import ApprovalRequest, RuntimeCompositionState, WorkflowRunState
from src.integrations.calendar_controls import CalendarCapabilityUnavailable, CalendarControlError
from src.runtime_plugins import calendar_seam as seam_module, inventory
from src.runtime_plugins.calendar_seam import (ADAPTER_OPERATIONS, EXEMPT_ROUTES, PROVIDER_ROLES, ROUTE_PREFIXES,
                                               UNAVAILABLE_CODE, calendar_seam)
from src.runtime_plugins.capability_seams import CapabilitySeam, seam, seam_for_path
from src.runtime_plugins.cutover import PROOF_GATED_DOMAINS, cutover_manifest
from src.runtime_plugins.ownership import (CALENDAR_DOMAIN, CAPABILITY_SEAM_DOMAINS, DOMAIN_PROVIDERS, DOMAINS,
                                           OPTIONAL_DOMAIN_INTRODUCTIONS, OPTIONAL_DOMAINS, PRE_OPTIONAL_DOMAINS,
                                           introduce_optional_domains_sync, legacy_composition_digest)
from src.runtime_plugins.profiles import BUNDLES, PROFILES
from src.runtime_plugins.trust import COACH_DOMAIN
from src.runtime_plugins.trust import DOMAIN_BUNDLES, is_pinned_domain
from tests.test_inference_accounting import accounting_db  # noqa: F401 - fixture
from tests.test_research_native_vertical import real_auth  # noqa: F401 - fixture

BUNDLE = "seraph-capabilities"
CALENDAR_ROWS = {
    *(f"src.integrations.calendar_reschedule_runtime:{name}" for name in (
        "create_consent", "execute", "observe", "paired_proof", "reserve_private", "snapshot", "run_owned")),
    "src.integrations.calendar_controls:_run_control",
}


def _new_seam() -> CapabilitySeam:
    """An unregistered seam of the same shape as the process one (the registry rejects a duplicate)."""
    return CapabilitySeam(CALENDAR_DOMAIN, capability="Calendar capability", route_prefixes=ROUTE_PREFIXES,
                          exempt_routes=EXEMPT_ROUTES)


# ------------------------------------------------------------------ tables

def test_the_calendar_row_is_an_optional_capability_seam_in_the_capabilities_bundle():
    # Appended after mail; #1335 GitHub, #1309 connectors and #1471 Coach follow (the order is additive).
    from src.runtime_plugins.ownership import CONNECTORS_DOMAIN, GITHUB_DOMAIN
    assert OPTIONAL_DOMAIN_INTRODUCTIONS[CALENDAR_DOMAIN] == "1334"
    assert OPTIONAL_DOMAINS[-4:] == (CALENDAR_DOMAIN, GITHUB_DOMAIN, CONNECTORS_DOMAIN, COACH_DOMAIN)
    assert CALENDAR_DOMAIN in CAPABILITY_SEAM_DOMAINS and DOMAINS == (*PRE_OPTIONAL_DOMAINS, *OPTIONAL_DOMAINS)
    assert DOMAIN_BUNDLES[CALENDAR_DOMAIN] == BUNDLE == calendar_seam.bundle
    assert seam(CALENDAR_DOMAIN) is calendar_seam
    assert seam_for_path("/api/calendar/connections/c1/verify") is calendar_seam
    assert seam_for_path("/api/capabilities/calendar/reschedule/operations/preview") is calendar_seam
    assert seam_for_path("/api/calendars") is None and seam_for_path("/api/governed-schedules") is None
    assert seam_for_path("/api/capabilities/mail/messages/scan") is not calendar_seam
    assert CALENDAR_DOMAIN in next(bundle for bundle in BUNDLES if bundle.name == BUNDLE).domains
    assert not is_pinned_domain(CALENDAR_DOMAIN) and DOMAIN_PROVIDERS[CALENDAR_DOMAIN] == "python"
    assert set(PROVIDER_ROLES) == {"control", "read", "reschedule"}
    assert ADAPTER_OPERATIONS == {"calendar.read_events"}
    assert all(BUNDLE in profile.bundles for profile in PROFILES.values())


def test_boot_cuts_the_seam_over_only_on_its_proof_and_it_needs_no_other_domain():
    entry = next(item for item in cutover_manifest() if item.domain == CALENDAR_DOMAIN)
    assert entry.prerequisites == ()
    assert CALENDAR_DOMAIN in PROOF_GATED_DOMAINS  # #1211: boot cuts it over on its own proof
    assert not any(CALENDAR_DOMAIN in item.prerequisites for item in cutover_manifest())


def test_every_calendar_inventory_row_has_the_seam_as_its_owner_and_no_gap_is_left():
    owned = {row.key for row in inventory.OWNERS if row.domain == CALENDAR_DOMAIN}
    assert CALENDAR_ROWS <= owned
    assert {key for key in owned if "_full_services" in key} == {
        f"src.runtime_plugins.application:_full_services[step=calendar_seam.{step}]" for step in ("begin", "attach", "detach")}
    assert all(row.bundle == BUNDLE and row.provider == "python" and not row.required
               for row in inventory.OWNERS if row.domain == CALENDAR_DOMAIN)
    assert not any(row.target == CALENDAR_DOMAIN for row in inventory.GAPS)
    assert CALENDAR_DOMAIN not in inventory.PLANNED_SEAMS and "#1334" not in inventory.GAP_OWNERS
    for row in (*inventory.OWNERS, *inventory.GAPS):
        if row.key.startswith(("src.integrations.calendar_reschedule_runtime:", "src.integrations.calendar_controls:")):
            assert isinstance(row, inventory.Owner) and row.domain == CALENDAR_DOMAIN, row.key


GATED = {("POST", "/api/calendar/connections/{connection_id}/verify"),
         ("GET", "/api/calendar/connections/{connection_id}/events"),
         ("POST", "/api/calendar/connections/{connection_id}/sync"),
         ("POST", "/api/capabilities/calendar/reschedule/profiles/verify-pair"),
         ("POST", "/api/capabilities/calendar/reschedule/operations/preview"),
         ("POST", "/api/capabilities/calendar/reschedule/operations/{job_id}/execute"),
         ("POST", "/api/capabilities/calendar/reschedule/operations/{job_id}/observe")}


def test_every_calendar_route_is_classified_gated_or_exempt():
    from src.api.calendar import router
    seen = set()
    for route in router.routes:
        path = "/api" + route.path
        if path.startswith("/api/governed-schedules"):
            assert seam_for_path(path) is None  # scheduler-owned, never served by this seam
            continue
        concrete = path.replace("{", "x").replace("}", "")
        for method in route.methods:
            assert calendar_seam.serves(concrete), path
            seen.add((method, path))
            assert calendar_seam.exempt(method, concrete) == ((method, path) not in GATED), (method, path)
    assert GATED <= seen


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


def test_an_install_with_the_other_optional_rows_gains_one_audited_calendar_row_once(tmp_path):
    base = (*PRE_OPTIONAL_DOMAINS, *(domain for domain in OPTIONAL_DOMAINS if domain != CALENDAR_DOMAIN))
    engine = _sync_db(tmp_path / "pre.db", base)
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 4 "
                                "WHERE runtime_domain = 'seraph.memory.v1'"))
        before = connection.execute(text("SELECT * FROM runtime_composition_states ORDER BY runtime_domain")).all()
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == [CALENDAR_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        rows = {row[0]: tuple(row[1:]) for row in connection.execute(text(
            "SELECT runtime_domain, owner_kind, epoch, composition_digest, state, recovery_receipt_ref, provider "
            "FROM runtime_composition_states"))}
        events = _introduced(connection)
    engine.dispose()
    assert set(rows) == set(DOMAINS)
    assert rows[CALENDAR_DOMAIN] == ("legacy", 1, legacy_composition_digest(CALENDAR_DOMAIN), "ready", None, "python")
    assert {row[0]: tuple(row[1:]) for row in before} == {domain: rows[domain] for domain in base}
    assert [(item["runtime_domain"], item["introduced_by"], item["optional"]) for item in events] == [
        (CALENDAR_DOMAIN, "1334", True)]


def test_an_install_with_only_the_calendar_row_gains_the_others_and_keeps_it(tmp_path):
    engine = _sync_db(tmp_path / "only-calendar.db", (*PRE_OPTIONAL_DOMAINS, CALENDAR_DOMAIN))
    with engine.begin() as connection:
        connection.execute(text("UPDATE runtime_composition_states SET epoch = 3 WHERE runtime_domain = :d"),
                           {"d": CALENDAR_DOMAIN})
    others = [domain for domain in OPTIONAL_DOMAINS if domain != CALENDAR_DOMAIN]
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == others
    with engine.begin() as connection:
        assert introduce_optional_domains_sync(connection) == []
        epoch = connection.execute(text("SELECT epoch FROM runtime_composition_states WHERE runtime_domain = :d"),
                                   {"d": CALENDAR_DOMAIN}).scalar_one()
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
            RuntimeCompositionState.runtime_domain == CALENDAR_DOMAIN).values(**values))


@pytest.mark.asyncio
async def test_an_unattached_seam_admits_as_before(db):
    assert _new_seam().evaluate() is None
    assert calendar_seam.phase == "unmanaged" and seam_module.available()
    seam_module.require()
    seam_module.require_native()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["blocked", "draining"])
async def test_a_non_ready_owner_refuses_with_the_typed_503_and_a_ready_one_reopens(db, state):
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.dispatch import NativeServiceBlocked
    await _seed()
    await _set_row(state=state, epoch=2)
    await calendar_seam.attach(cordis_host, bundles=None, audit=False)
    with pytest.raises(CalendarCapabilityUnavailable) as refused:
        seam_module.require()
    assert isinstance(refused.value, CalendarControlError)
    assert (refused.value.code, refused.value.status_code, refused.value.recovery_action) == (
        UNAVAILABLE_CODE, 503, "finish_owner_transition")
    assert refused.value.extra == {"domain": CALENDAR_DOMAIN, "state": state, "reason": f"capability_owner_{state}"}
    with pytest.raises(NativeServiceBlocked) as native:
        seam_module.require_native()
    assert native.value.reason_code == UNAVAILABLE_CODE
    await _set_row(state="ready", epoch=3)
    assert (await calendar_seam.refresh())["state"] == "active" and seam_module.available()


@pytest.mark.asyncio
async def test_a_cordis_owner_admits_only_while_the_child_proves_its_plugin(db):
    from tests.test_cordis_services_core import _boot_host
    await _seed()
    await _set_row(owner_kind="cordis", epoch=2, composition_digest="d" * 64)
    host = _boot_host({CALENDAR_DOMAIN: "d" * 64})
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
    status = next(item for item in seams if item["domain"] == CALENDAR_DOMAIN)
    assert (status["phase"], status["state"], status["roles"]) == ("attached", "active",
                                                                     ["control", "read", "reschedule"])
    await _set_row(state="blocked", epoch=2)
    await calendar_seam.refresh()
    for method, path in (("POST", "calendar/connections/c1/verify"), ("GET", "calendar/connections/c1/events"),
                         ("POST", "calendar/connections/c1/sync"),
                         ("POST", "capabilities/calendar/reschedule/profiles/verify-pair"),
                         ("POST", "capabilities/calendar/reschedule/operations/preview"),
                         ("POST", "capabilities/calendar/reschedule/operations/j1/execute"),
                         ("POST", "capabilities/calendar/reschedule/operations/j1/observe")):
        response = await client.request(method, "/api/" + path, **({} if method == "GET" else {"json": {}}))
        assert response.status_code == 503, path
        detail = response.json()["detail"]
        assert (detail["code"], detail["domain"], detail["recovery_action"]) == (
            "capability_owner_blocked", CALENDAR_DOMAIN, "finish_owner_transition"), path
    for method, path in (("GET", "calendar/connections"), ("GET", "calendar/connections/c1/calendars"),
                         ("GET", "calendar/connections/c1/sync"), ("DELETE", "calendar/connections/c1"),
                         ("DELETE", "calendar/read-consents/c1"),
                         ("GET", "capabilities/calendar/reschedule/operations/j1"),
                         ("POST", "capabilities/calendar/reschedule/operations/j1/cancel"),
                         ("POST", "capabilities/calendar/reschedule/operations/j1/decision"),
                         ("POST", "capabilities/calendar/reschedule/consents/c1/revoke")):
        response = await client.request(method, "/api/" + path)
        assert not (response.status_code == 503 and CALENDAR_DOMAIN in response.text), (method, path)
    # Nothing else degrades: the seam is optional.
    assert (await client.get("/api/tools")).status_code == 200


# ------------------------------------------------------------------ connection verification

async def _jobs(factory):
    async with factory.accounting_sessions() as session:
        return (await session.execute(select(WorkflowRunState))).scalars().all()


@pytest.mark.asyncio
async def test_a_closed_seam_refuses_verification_inside_its_admission_and_keeps_revocation(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    """The prepared app has no seam middleware, so this reaches the owner's own check
    inside the durable admission insert: no job, no contact; revocation still runs."""
    from src.memory import evidence_dependencies
    from tests.test_calendar_reschedule_native import ident, prepared
    client, post, google, *_rest = await prepared(accounting_db, monkeypatch)
    factory = accounting_db[2]
    try:
        created = (await post("calendar/connections", {"schema_version": 1, "service": "calendar_readonly",
                                                       "label": "Second", "client_id": "synthetic-client",
                                                       "refresh_token": "second", "idempotency_key": ident()}))["connection"]
        jobs, contacts = len(await _jobs(factory)), len(google.calls)
        real = evidence_dependencies.recheck_run_dependencies
        inside = []

        async def closing(db_session, run, dependencies):
            await real(db_session, run, dependencies)
            inside.append(db_session.in_transaction())
            calendar_seam.begin()  # the seam closes while the admitting insert is open
        monkeypatch.setattr(evidence_dependencies, "recheck_run_dependencies", closing)
        response = await client.post("/api/calendar/connections/" + created["connection_id"] + "/verify",
                                     json={"expected_revision": created["revision"], "idempotency_key": ident()})
        assert response.status_code == 503, response.text
        detail = response.json()["detail"]
        assert (detail["code"], detail["domain"]) == (UNAVAILABLE_CODE, CALENDAR_DOMAIN)
        assert inside == [True]
        assert len(await _jobs(factory)) == jobs and len(google.calls) == contacts
        monkeypatch.setattr(evidence_dependencies, "recheck_run_dependencies", real)
        # Revocation is local data management: it still runs, with no contact.
        revoked = await client.request("DELETE", "/api/calendar/connections/" + created["connection_id"],
                                       json={"expected_revision": created["revision"], "idempotency_key": ident()})
        assert revoked.status_code == 200, revoked.text
        assert len(google.calls) == contacts
    finally:
        await client.aclose()


# ------------------------------------------------------------------ reschedule

async def _operation_state(factory, job_id):
    async with factory.accounting_sessions() as session:
        run = await session.scalar(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id))
        checkpoint = json.loads(run.checkpoint_context_json)
        approval = await session.get(ApprovalRequest, checkpoint["preview"]["approval_id"])
        return run.status, json.loads(run.effect_receipts_json), "intent" in checkpoint, approval.status


def _patches(google):
    return [call for call in google.calls if call["method"] == "PATCH"]


@pytest.mark.asyncio
async def test_a_closed_seam_refuses_pair_verification_preview_and_observation_before_any_job(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    from tests.test_calendar_reschedule_native import ident, prepared
    client, _post, google, preview, proposal, _consent, permission, _owner = await prepared(accounting_db, monkeypatch)
    factory = accounting_db[2]
    base = "/api/capabilities/calendar/reschedule/"
    try:
        profiles = {row["connection_id"]: row["revision"]
                    for row in (await client.get(base + "profiles")).json()["profiles"]}
        pair = {key: permission[key] for key in ("read_connection_id", "write_connection_id", "event_binding_id",
                                                 "expected_event_binding_revision", "goal_id", "goal_revision",
                                                 "acknowledge_identity_and_selected_calendar_read")}
        pair.update(expected_read_revision=profiles[pair["read_connection_id"]],
                    expected_write_revision=profiles[pair["write_connection_id"]])
        contacts = len(google.calls)
        calendar_seam.begin()
        # The exact replay of admitted work still answers while closed, with no contact.
        replay = await client.post(base + "operations/preview", json=proposal)
        assert replay.status_code == 200 and replay.json()["job_id"] == preview["job_id"], replay.text
        assert len(google.calls) == contacts
        # Cancelling (exempt) frees the goal's one outstanding slot, so the refusals
        # below are the seam's own, decided last inside the admission insert.
        current = (await client.get(base + "operations/" + preview["job_id"])).json()
        cancelled = await client.post(base + "operations/" + preview["job_id"] + "/cancel",
                                      json={"expected_revision": current["revision"], "request_uuid": ident()})
        assert cancelled.status_code == 200, cancelled.text
        jobs = len(await _jobs(factory))
        for path, body in (("profiles/verify-pair", {**pair, "request_uuid": ident()}),
                           ("operations/preview", {**proposal, "request_uuid": ident()})):
            response = await client.post(base + path, json=body)
            assert response.status_code == 503, (path, response.text)
            detail = response.json()["detail"]
            assert (detail["code"], detail["domain"]) == (UNAVAILABLE_CODE, CALENDAR_DOMAIN), path
        assert len(await _jobs(factory)) == jobs and len(google.calls) == contacts
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_closed_seam_refuses_the_write_at_entry_and_leaves_it_paused_and_approved(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    from src.runtime_plugins.bridge import cordis_host
    from tests.test_calendar_reschedule_native import prepared
    client, _post, google, preview, *_rest = await prepared(accounting_db, monkeypatch)
    factory = accounting_db[2]
    execute = "/api/capabilities/calendar/reschedule/operations/" + preview["job_id"] + "/execute"
    try:
        contacts = len(google.calls)
        calendar_seam.begin()
        response = await client.post(execute, json={})
        assert response.status_code == 503, response.text
        detail = response.json()["detail"]
        assert (detail["code"], detail["domain"]) == (UNAVAILABLE_CODE, CALENDAR_DOMAIN)
        # No lease, contact, approval use or intent: the operation still awaits its write.
        assert len(google.calls) == contacts
        assert await _operation_state(factory, preview["job_id"]) == ("paused", [], False, "approved")
        # Once the seam is active again the same approved operation writes exactly once.
        await _seed()
        assert (await calendar_seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"
        written = await client.post(execute, json={})
        assert written.status_code == 200, written.text
        assert written.json()["outcome"] == "verified_reschedule" and len(_patches(google)) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_seam_closed_inside_the_admitting_queue_transition_leaves_the_operation_untouched(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    """The write attempt's admission is its paused -> queued transition. A seam that
    closes inside that writer (at its last await) refuses it: the operation stays
    paused, its approval approved, with no lease, attempt or contact."""
    from src.workflows import job_runtime
    from tests.test_calendar_reschedule_native import prepared
    client, _post, google, preview, *_rest = await prepared(accounting_db, monkeypatch)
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
            calendar_seam.begin()  # the seam closes while the admitting writer is open
    monkeypatch.setattr(job_runtime, "_verify_native_child_sql_scope", closing)
    try:
        contacts = len(google.calls)
        response = await client.post("/api/capabilities/calendar/reschedule/operations/" + preview["job_id"]
                                     + "/execute", json={})
        assert response.status_code == 503 and response.json()["detail"]["code"] == UNAVAILABLE_CODE, response.text
        assert inside == [(True, "paused")]
        assert await _operation_state(factory, preview["job_id"]) == ("paused", [], False, "approved")
        async with factory.accounting_sessions() as session:
            run = await session.scalar(select(WorkflowRunState).where(
                WorkflowRunState.run_identity == preview["job_id"]))
            assert (run.revision, run.attempt_count, run.fencing_token) == before
            assert run.lease_owner is None and run.lease_expires_at is None
        assert len(google.calls) == contacts and _patches(google) == []
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_seam_closed_during_the_pre_write_reads_still_writes_exactly_once(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    """Admitted work runs to the end: the seam closes after the queue transition (here
    as the write-once intent writer opens, after every pre-write read), and the same
    attempt still consumes the approval, patches once and verifies it."""
    from src.integrations import calendar_reschedule_runtime
    from tests.test_calendar_reschedule_native import prepared
    client, _post, google, preview, *_rest = await prepared(accounting_db, monkeypatch)
    factory = accounting_db[2]
    real = calendar_reschedule_runtime.claim_intent
    closed = []

    async def closing(db_session, *args, **kwargs):
        calendar_seam.begin()
        closed.append(seam_module.available())
        return await real(db_session, *args, **kwargs)
    monkeypatch.setattr(calendar_reschedule_runtime, "claim_intent", closing)
    try:
        response = await client.post("/api/capabilities/calendar/reschedule/operations/" + preview["job_id"]
                                     + "/execute", json={})
        assert response.status_code == 200, response.text
        assert response.json()["outcome"] == "verified_reschedule" and closed == [False]
        status, effects, intent, approval = await _operation_state(factory, preview["job_id"])
        assert (status, intent, approval) == ("succeeded", True, "consumed")
        assert len(effects) == 1 and effects[0]["status"] == "succeeded"
        assert len(_patches(google)) == 1
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_generic_resume_never_queues_an_approved_reschedule_around_the_seam(
        accounting_db, real_auth, monkeypatch):  # noqa: F811
    """#1386 (parity with #1335): the generic typed workflow control refuses a reschedule
    write, and the job ledger refuses its paused -> queued transition from any caller
    without a seam-aware ``queue_authority_check``. The operation stays paused, its
    approval approved, with no lease, attempt or contact; the real ``execute`` still
    writes it once after."""
    from fastapi import HTTPException
    from src.api import workflows
    from src.integrations.calendar_reschedule import SEND_KIND
    from src.workflows.job_runtime import (SEAM_ADMITTED_SEND_KINDS, DurableJobTransitionError,
                                           durable_job_repository)
    from tests.test_calendar_reschedule_native import prepared
    assert SEND_KIND in SEAM_ADMITTED_SEND_KINDS
    client, _post, google, preview, *_rest = await prepared(accounting_db, monkeypatch)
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
            assert (refused.value.status_code, refused.value.detail) == (409, "calendar_reschedule_controls_required")
        with pytest.raises(DurableJobTransitionError, match="capability admission"):
            await durable_job_repository.resume_job(job_id, expected_revision=current["revision"])
        with pytest.raises(DurableJobTransitionError, match="capability admission"):
            await durable_job_repository.queue_job(job_id, expected_state="paused",
                                                   expected_revision=current["revision"])
        assert await row() == before and before[0] == "paused" and before[4] is None
        assert await _operation_state(factory, job_id) == ("paused", [], False, "approved")
        assert len(google.calls) == contacts and _patches(google) == []
        # The seam-aware owner is unaffected: the same approved operation writes exactly once.
        written = await client.post("/api/capabilities/calendar/reschedule/operations/" + job_id + "/execute",
                                    json={})
        assert written.status_code == 200, written.text
        assert written.json()["outcome"] == "verified_reschedule" and len(_patches(google)) == 1
    finally:
        await client.aclose()


# ------------------------------------------------------------------ connection sync

@pytest.mark.asyncio
async def test_a_closed_seam_refuses_a_calendar_sync_inside_its_admission_and_leaves_gmail_sync(source, monkeypatch):
    import httpx
    from src.db.models import CalendarReadConsent, GoogleServiceConnection
    from src.integrations import connection_sync as sync
    from src.integrations.google_calendar import GoogleCalendarReadonlyAdapter
    from src.memory import evidence_dependencies
    from src.vault import encrypt
    from tests.test_connection_sync import OWNER, Provider, install_provider, request
    runtime, timestamp, db_factory, _workspace = source
    calendar_seam.begin()
    async with db_factory() as db:
        connection = await db.get(GoogleServiceConnection, "connection")
        connection.service = "calendar_readonly"
        db.add(CalendarReadConsent(consent_id="calendar-grant", owner_principal_id=OWNER.principal_id,
                                   owner_session_id=OWNER.session_id, connection_id="connection", connection_revision=1,
                                   calendar_id=encrypt("calendar"), goal_id="goal", goal_revision=1,
                                   allowed_fields_json='["summary","start","end"]', window_minutes=10080,
                                   max_events=50, sync_metadata_limit=50, expires_at=timestamp + timedelta(hours=1),
                                   created_at=timestamp, consent_digest="calendar-fixture-digest"))
    calls = []

    def respond(req):
        calls.append(req)
        return httpx.Response(500)
    monkeypatch.setattr(sync, "GoogleCalendarReadonlyAdapter", lambda connection, **kwargs: GoogleCalendarReadonlyAdapter(
        connection, transport=httpx.MockTransport(respond), resolver=lambda *_: ["8.8.8.8"], **kwargs))
    body = request(timestamp, uuid="calendar-closed").model_dump(mode="json")
    body["input"]["source_scope"] = {"provider": "calendar", "consents": [{"id": "calendar-grant", "revision": 1}],
                                     "selected_private_items": [], "acknowledge_private_read": False}
    body["input"]["window"] = {"start": timestamp.isoformat(), "end": (timestamp + timedelta(days=7)).isoformat()}

    async def calendar_jobs():
        async with db_factory() as db:
            rows = (await db.execute(select(WorkflowRunState))).scalars().all()
            return [row for row in rows if json.loads(row.declared_authority_json or "{}").get("capability_id")
                    == "calendar.events.read"]
    async with db_factory() as db:
        before = (await db.get(GoogleServiceConnection, "connection")).model_dump()
    # Closed before the request: refused inside the admission insert, nothing written.
    with pytest.raises(CalendarCapabilityUnavailable):
        await runtime.synchronize(OWNER, sync.SyncRequest.model_validate(body))
    # Closed while the admitting insert is open: refused from inside it.
    from src.runtime_plugins.bridge import cordis_host
    assert (await calendar_seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"
    real = evidence_dependencies.recheck_run_dependencies
    inside = []

    async def closing(db_session, run, dependencies):
        await real(db_session, run, dependencies)
        inside.append(db_session.in_transaction())
        calendar_seam.begin()
    monkeypatch.setattr(evidence_dependencies, "recheck_run_dependencies", closing)
    with pytest.raises(CalendarCapabilityUnavailable):
        await runtime.synchronize(OWNER, sync.SyncRequest.model_validate(body))
    assert inside == [True] and calls == [] and await calendar_jobs() == []
    async with db_factory() as db:
        after = (await db.get(GoogleServiceConnection, "connection")).model_dump()
    assert after == before  # no reservation, cursor or pointer was taken
    # Gmail sync is the connections domain's (#1333): it still runs with the calendar seam closed.
    assert not seam_module.available()
    async with db_factory() as db:
        (await db.get(GoogleServiceConnection, "connection")).service = "gmail_readonly"
    install_provider(monkeypatch, Provider(timestamp, count=1))
    assert (await runtime.synchronize(OWNER, request(timestamp, uuid="gmail-open")))["status"] == "succeeded"


# ------------------------------------------------------------------ Cordis bound adapter

@pytest.mark.asyncio
async def test_a_closed_seam_refuses_a_cordis_calendar_read_before_any_governed_job(db):
    from src.runtime_plugins.bound_adapters import operation_admission_check, require_operation_seam
    from src.runtime_plugins.dispatch import NativeServiceBlocked
    from src.runtime_plugins.governed_services import execute_native_connection_operation
    arguments = {"connection_ref": "c1", "expected_connection_revision": 1, "calendar_consent_id": "k1",
                 "expected_consent_revision": 1, "max_events": 5}
    check = operation_admission_check("calendar.read_events")
    assert check is not None and operation_admission_check("calendar.unknown") is None
    await check(None, None)  # an unmanaged seam admits as before
    calendar_seam.begin()
    with pytest.raises(NativeServiceBlocked) as refused:
        require_operation_seam("calendar.read_events")
    assert refused.value.reason_code == UNAVAILABLE_CODE
    with pytest.raises(NativeServiceBlocked):
        await check(None, None)  # the governed admission insert's own check refuses too
    with pytest.raises(NativeServiceBlocked) as entry:
        # Refused at entry, before the operator, host or job ledger is touched.
        await execute_native_connection_operation(operator=None, operation="calendar.read_events",
                                                  arguments=arguments, idempotency_key="seam-closed")
    assert entry.value.reason_code == UNAVAILABLE_CODE
    from src.db.engine import get_session
    async with get_session() as session:
        assert (await session.execute(select(WorkflowRunState))).scalars().all() == []


# The connection-sync fixture (real SQLite, Vault and ConnectionSyncService; Google is a MockTransport).
from tests.test_connection_sync import source  # noqa: E402,F401 - fixture

"""#1367 / #1385: background owners that read Google are admitted by the mail and calendar seams.

Each owner checks its seam once, inside the transaction that admits its work,
as the last step before that commit: a Gmail connection sync's root insert, a
governed Gmail watch occurrence, a governed Calendar due-event occurrence and
the WorkBoard reply-draft / meeting-prep job insert (the meeting-prep board
path is in ``test_calendar_manual_vertical``). A refusal leaves no job,
occurrence, claim or provider contact and is visible; reading an already
synchronized item never contacts Google and stays with connections. Provider
HTTP is always an intercepted fake.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from config.settings import settings
from src.db.models import BackgroundJobStatus, GovernedScheduleOccurrence, ScheduledJobRun, WorkflowRunState
from src.integrations.gmail_read import GmailReadError
from src.runtime_plugins.bridge import cordis_host
from src.runtime_plugins.calendar_seam import calendar_seam
from src.runtime_plugins.mail_seam import UNAVAILABLE_CODE as MAIL_UNAVAILABLE, mail_seam
from src.runtime_plugins.calendar_seam import UNAVAILABLE_CODE as CALENDAR_UNAVAILABLE
from src.scheduler.scheduled_jobs import OCCURRENCE_SEAM_STATUS_SOURCE
from src.vault import crypto as vault_crypto


def _closing_inside(monkeypatch, seam, *, job_kind=None):
    """Close ``seam`` while an admitting ``admit_job`` insert is open (after its other awaits)."""
    from src.memory import evidence_dependencies
    real = evidence_dependencies.recheck_run_dependencies
    inside = []

    async def closing(db_session, run, dependencies):
        await real(db_session, run, dependencies)
        if job_kind is None or run.job_kind == job_kind:
            inside.append(db_session.in_transaction())
            seam.begin()
    monkeypatch.setattr(evidence_dependencies, "recheck_run_dependencies", closing)
    return inside


# ------------------------------------------------------------------ connection sync (#1367)

@pytest.mark.asyncio
async def test_a_closed_mail_seam_refuses_a_gmail_sync_inside_its_admission_and_keeps_item_reads(source, monkeypatch):
    from src.db.models import GoogleServiceConnection
    from src.integrations import connection_sync as sync
    from src.integrations.gmail_read import message_key
    from tests.test_connection_sync import OWNER, Provider, install_provider, request
    runtime, timestamp, db_factory, _workspace = source
    provider = Provider(timestamp, count=2)
    install_provider(monkeypatch, provider)

    async def gmail_jobs():
        async with db_factory() as db:
            rows = (await db.execute(select(WorkflowRunState))).scalars().all()
            return [row for row in rows if json.loads(row.declared_authority_json or "{}").get("capability_id")
                    == "mail.messages.read"]
    # An admitted sync while the seam is open, so there is a synchronized page to read later.
    selected = message_key(OWNER.principal_id, "connection", "m0")
    first = await runtime.synchronize(OWNER, request(timestamp, uuid="open", private=[selected]))
    assert first["status"] == "succeeded"
    contacts, jobs = len(provider.calls), len(await gmail_jobs())
    async with db_factory() as db:
        before = (await db.get(GoogleServiceConnection, "connection")).model_dump()
    # Closed before the request: refused inside the admission insert with the typed 503.
    mail_seam.begin()
    with pytest.raises(GmailReadError) as refused:
        await runtime.synchronize(OWNER, request(timestamp, uuid="closed"))
    assert (refused.value.code, refused.value.status_code) == (MAIL_UNAVAILABLE, 503)
    assert refused.value.extra["domain"] == mail_seam.domain
    # Closed while the admitting insert is open: refused from inside it.
    assert (await mail_seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"
    inside = _closing_inside(monkeypatch, mail_seam)
    with pytest.raises(GmailReadError) as refused_inside:
        await runtime.synchronize(OWNER, request(timestamp, uuid="closed-inside"))
    assert refused_inside.value.code == MAIL_UNAVAILABLE and inside == [True]
    assert len(provider.calls) == contacts and len(await gmail_jobs()) == jobs
    async with db_factory() as db:
        after = (await db.get(GoogleServiceConnection, "connection")).model_dump()
    assert after == before  # no reservation, cursor or pointer was taken
    # Reading a synchronized item only decrypts the stored page: it is served, with no contact.
    read = await runtime.read_item(OWNER, "connection", selected)
    assert read["item"]["content"]["body"] == "private-body"
    assert len(provider.calls) == contacts
    # The exact replay of admitted work is answered before the check.
    replay = await runtime.synchronize(OWNER, request(timestamp, uuid="open", private=[selected]))
    assert replay["replayed"] is True and len(provider.calls) == contacts
    # Calendar sync is unaffected by the mail seam (it has its own, #1334).
    assert calendar_seam.evaluate() is None
    del sync


# ------------------------------------------------------------------ governed Gmail watch (#1367)

async def _status(async_db, job_id):
    async with async_db() as db:
        return await db.get(BackgroundJobStatus, f"user_cron:{job_id}")


@pytest.mark.asyncio
async def test_a_closed_mail_seam_refuses_a_watch_occurrence_inside_its_admission(async_db, monkeypatch):
    from src.api import mail as mail_api
    from src.scheduler import governed_schedules, scheduled_jobs
    from src.db.models import ScheduledJob
    from tests.test_mail_reply_watch import CONNECTION, CONSENT, GOAL, LABEL, _operator, _request, _seed
    monkeypatch.setattr(vault_crypto, "_fernet", None)
    await _seed(async_db, monkeypatch)
    now = datetime.now(timezone.utc)
    created = await mail_api.create_mail_watch(_request({
        "schema_version": 1, "connection_id": CONNECTION, "expected_connection_revision": 1,
        "mail_consent_id": CONSENT, "expected_source_consent_revision": 1, "goal_id": GOAL,
        "expected_goal_revision": 1, "label_ids": [LABEL],
        "cadence": {"kind": "hourly", "timezone": "UTC", "daily_hour": None, "daily_minute": None},
        "expires_at": (now + timedelta(hours=6)).isoformat(), "max_messages": 10,
        "idempotency_key": "watch-seam-key"}, _operator()))
    assert created.status_code == 201
    async with async_db() as db:
        binding = (await db.execute(select(mail_api.GovernedScheduleBinding))).scalar_one()
        job = await db.get(ScheduledJob, binding.scheduled_job_id)
        for run_id in ("watch-seam-run-1", "watch-seam-run-2"):
            db.add(ScheduledJobRun(id=run_id, scheduled_job_id=job.id, job_name=job.name, trigger_type="governed",
                                   action_type="gmail.scan_metadata.v1", status="started", started_at=now,
                                   metadata_json="{}"))
        await db.flush()
        job_payload = {"id": job.id, "enabled": True, "trigger_type": job.trigger_type,
                       "action_type": job.action_type, "action_spec": json.loads(job.action_spec_json),
                       "trigger_spec": json.loads(job.trigger_spec_json)}
    contacts = []

    class Adapter:
        def __init__(self, *_args, **_kwargs):
            contacts.append("constructed")

        async def list_message_ids(self, *_args, **_kwargs):
            contacts.append("list")
            raise GmailReadError("fixture_scan_stop", "admitted scan reached the provider boundary")

    monkeypatch.setattr("src.integrations.gmail_read.GoogleGmailReadonlyAdapter", Adapter)
    # The seam closes after the occurrence is reserved and claimed, before that transaction commits.
    real_claim = governed_schedules.claim_occurrence
    inside = []

    async def claim_then_close(db, occurrence, **kwargs):
        claimed = await real_claim(db, occurrence, **kwargs)
        inside.append(db.in_transaction())
        mail_seam.begin()
        return claimed
    monkeypatch.setattr(governed_schedules, "claim_occurrence", claim_then_close)
    slot = now.replace(minute=0, second=0, microsecond=0)
    result = await scheduled_jobs._run_governed_mail_metadata_scan(
        job_payload, scheduled_slot_utc=slot, scheduled_run_id="watch-seam-run-1")
    assert inside == [True]
    assert (result["status"], result["failure_code"], result["provider_contact"]) == ("blocked", MAIL_UNAVAILABLE,
                                                                                      False)
    assert result["occurrence_id"] is None and contacts == []
    async with async_db() as db:
        # Nothing spent: no occurrence row, no claim, no run binding.
        assert (await db.execute(select(GovernedScheduleOccurrence))).scalars().all() == []
        run = await db.get(ScheduledJobRun, "watch-seam-run-1")
        assert json.loads(run.metadata_json) == {}
    status = await _status(async_db, job.id)
    assert (status.state, status.reason_code, status.source) == ("blocked", MAIL_UNAVAILABLE,
                                                                OCCURRENCE_SEAM_STATUS_SOURCE)
    # Reopened, the same slot is admitted and runs to its provider boundary; the block clears.
    monkeypatch.setattr(governed_schedules, "claim_occurrence", real_claim)
    assert (await mail_seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"
    with pytest.raises(GmailReadError):
        await scheduled_jobs._run_governed_mail_metadata_scan(
            job_payload, scheduled_slot_utc=slot, scheduled_run_id="watch-seam-run-2")
    assert contacts == ["constructed", "list"]
    async with async_db() as db:
        occurrence = (await db.execute(select(GovernedScheduleOccurrence))).scalar_one()
        assert occurrence.durable_job_id == "watch-seam-run-2"
    assert (await _status(async_db, job.id)).state == "ok"


# ------------------------------------------------------------------ governed Calendar observation (#1385)

@pytest.mark.asyncio
async def test_a_closed_calendar_seam_refuses_a_due_event_occurrence_with_nothing_spent(async_db, monkeypatch):
    from src.scheduler.scheduled_jobs import execute_scheduled_job
    from tests.test_calendar_governed_schedules import _SchedulerProvider, _seed_real_schedule
    monkeypatch.setattr(settings, "vault_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(vault_crypto, "_fernet", None)
    provider = _SchedulerProvider()
    monkeypatch.setattr("src.integrations.google_calendar.request_pinned_https", provider)
    job_id = await _seed_real_schedule(async_db)
    slot = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    calendar_seam.begin()
    await execute_scheduled_job(job_id, scheduled_slot_utc=slot)
    assert provider.calls == []
    async with async_db() as db:
        assert (await db.execute(select(GovernedScheduleOccurrence))).scalars().all() == []
        run = (await db.execute(select(ScheduledJobRun).where(ScheduledJobRun.scheduled_job_id == job_id))).scalar_one()
        assert run.status == "blocked"
        assert json.loads(run.metadata_json)["failure_code"] == CALENDAR_UNAVAILABLE
    status = await _status(async_db, job_id)
    assert (status.state, status.reason_code, status.source) == ("blocked", CALENDAR_UNAVAILABLE,
                                                                OCCURRENCE_SEAM_STATUS_SOURCE)
    # Mail is a different seam: closing calendar leaves it open.
    assert mail_seam.evaluate() is None
    # Reopened, the same slot is reserved, read and settled; the block clears.
    assert (await calendar_seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"
    await execute_scheduled_job(job_id, scheduled_slot_utc=slot)
    assert provider.calls
    async with async_db() as db:
        occurrence = (await db.execute(select(GovernedScheduleOccurrence))).scalar_one()
        assert occurrence.state == "succeeded"
    assert (await _status(async_db, job_id)).state == "ok"


# ------------------------------------------------------------------ WorkBoard source jobs (#1367, #1385)

def test_the_board_source_jobs_are_admitted_by_their_seams():
    from src.runtime_plugins import calendar_seam as calendar_module, mail_seam as mail_module
    from src.work_board.dispatcher import (_STABLE_REASON_CODES, _google_seam_refusal_code,
                                           _google_source_admission, _google_source_seam)
    assert _google_source_seam("work.mail-reply-draft.v1") is mail_module
    assert _google_source_seam("calendar.meeting-prep.v1") is calendar_module
    assert _google_source_seam("work.document-compare.v1") is None
    assert _google_source_admission("work.mail-reply-draft.v1", None) is mail_module.admission_check
    assert _google_source_admission("calendar.meeting-prep.v1", None) is calendar_module.admission_check
    assert {MAIL_UNAVAILABLE, CALENDAR_UNAVAILABLE} <= _STABLE_REASON_CODES
    assert _google_seam_refusal_code(GmailReadError(MAIL_UNAVAILABLE, "x", status_code=503)) == MAIL_UNAVAILABLE
    assert _google_seam_refusal_code(GmailReadError("mail_message_not_found", "x")) is None


@pytest.mark.asyncio
async def test_a_closed_mail_seam_refuses_a_reply_draft_job_inside_its_admission_insert(db, monkeypatch):
    """The reply-draft root's admission guard is the mail seam's; refused, the insert never lands."""
    from src.work_board.dispatcher import _google_source_admission
    from src.workflows.job_runtime import DurableJobIdentity, DurableJobRepository, DurableJobSpec, _digest
    jobs = DurableJobRepository()
    spec = DurableJobSpec(
        identity=DurableJobIdentity(job_id="mail-reply-seam-1", owner_kind="user",
                                    owner_principal_id="operator:seam", job_kind="mail_reply_draft",
                                    capability_version="1", idempotency_scope="work-board-attempt",
                                    idempotency_key="seam-binding-1"),
        inputs={"message_binding_id": "m1"}, declared_authority={"capability_id": "work.mail-reply-draft.v1", "principal": "operator:seam", "owner_kind": "user"},
        deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5), max_attempts=1,
        budget_microusd=0, budget_digest=_digest({"budget_microusd": 0}))
    from src.memory import evidence_dependencies
    real = evidence_dependencies.recheck_run_dependencies
    inside = _closing_inside(monkeypatch, mail_seam, job_kind="mail_reply_draft")
    with pytest.raises(GmailReadError) as refused:
        await jobs.admit_job(spec, admission_authority_check=_google_source_admission("work.mail-reply-draft.v1",
                                                                                         None))
    assert refused.value.code == MAIL_UNAVAILABLE and inside == [True]
    assert await jobs.get_job("mail-reply-seam-1") is None
    # Reopened, the same admission lands; its exact replay is then answered before the check.
    assert (await mail_seam.attach(cordis_host, bundles=None, audit=False))["state"] == "active"
    monkeypatch.setattr(evidence_dependencies, "recheck_run_dependencies", real)
    admitted = await jobs.admit_job(spec, admission_authority_check=_google_source_admission(
        "work.mail-reply-draft.v1", None))
    assert admitted["status"] == "accepted"
    mail_seam.begin()
    replay = await jobs.admit_job(spec, admission_authority_check=_google_source_admission(
        "work.mail-reply-draft.v1", None))
    assert replay["job_id"] == "mail-reply-seam-1"


# The connection-sync fixture (real SQLite, Vault and ConnectionSyncService; Google is a MockTransport).
from tests.test_connection_sync import source  # noqa: E402,F401 - fixture

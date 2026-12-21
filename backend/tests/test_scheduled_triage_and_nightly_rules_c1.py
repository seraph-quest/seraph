"""Journey tests for scheduled nightly judgment-rule drafting (#1314) and
quiet-hours connector triage ingest (#1683).

Exercises the real ``init_scheduler()`` registration, ``runtime_lifecycle``
activation/fencing, ``use_fake_clock``, and per-test SQLite ``service_db`` with
zero model inference and zero outbound writes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
import pytest
from sqlalchemy import update
from sqlmodel import select

from src.approval.runtime import get_current_trust_principal
from src.auth import service as auth_service
from src.db import engine as db_engine
from src.db.engine import commit_guard
from src.db.models import (
    ApprovalRequest,
    AuditEvent,
    ConnectorEvidence,
    GuardianInboxDisposition,
    Memory,
    MemoryEpisode,
    MemoryKind,
    OperatorSession,
    RuntimeCompositionState,
)
from src.guardian.inbox import InboxError, apply_action
from src.memory.dreaming_promotion import (
    _JUDGMENT_RULE_TOOL_NAME,
    JudgmentRuleStatus,
)
from src.runtime_plugins.lifecycle import (
    SCHEDULER_GATED_JOBS,
    runtime_lifecycle,
)
from src.runtime_plugins.ownership import SCHEDULER_DOMAIN
from src.scheduler.engine import init_scheduler, shutdown_scheduler
from src.scheduler.jobs import connector_triage as connector_triage_job
from src.scheduler.jobs import nightly_judgment_rules as nightly_rules_job
from src.security.trust_contract import AuthorityGrant
from tests.support.clock import use_fake_clock
from tests.support.composition import set_scheduler_default
from tests.test_cordis_services_core import service_db  # noqa: F401

pytestmark = pytest.mark.asyncio


def _hash(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _make_session(
    *,
    session_id: str,
    principal_id: str,
    now: datetime,
    token_hash: str | None = None,
    idle_delta: timedelta = timedelta(hours=2),
    absolute_delta: timedelta = timedelta(days=1),
    idle_expires_at: datetime | None = None,
    absolute_expires_at: datetime | None = None,
    revoked_at: datetime | None = None,
    replaced_by_id: str | None = None,
    is_bearer_tombstone: bool = False,
) -> OperatorSession:
    return OperatorSession(
        id=session_id,
        token_hash=token_hash if token_hash is not None else _hash(f"token:{session_id}"),
        principal_id=principal_id,
        created_at=now - timedelta(minutes=10),
        last_seen_at=now - timedelta(minutes=1),
        idle_expires_at=idle_expires_at if idle_expires_at is not None else now + idle_delta,
        absolute_expires_at=(
            absolute_expires_at if absolute_expires_at is not None else now + absolute_delta
        ),
        revoked_at=revoked_at,
        replaced_by_id=replaced_by_id,
        is_bearer_tombstone=is_bearer_tombstone,
    )


def _make_evidence(
    *,
    evidence_id: str,
    owner_principal_id: str,
    connector_id: str,
    connection_id: str,
    capability_id: str,
    provenance: dict[str, str],
    dedupe_key: str,
    now: datetime,
    dedupe_digest: str | None = None,
    purged_at: datetime | None = None,
) -> ConnectorEvidence:
    return ConnectorEvidence(
        evidence_id=evidence_id,
        owner_principal_id=owner_principal_id,
        connector_id=connector_id,
        connection_id=connection_id,
        connection_revision=1,
        capability_id=capability_id,
        grant_id=f"grant:{connector_id}",
        grant_revision=1,
        manifest_digest=_hash(f"manifest:{connector_id}"),
        job_id=f"job:{evidence_id}",
        data_class="message",
        provenance_json=json.dumps(provenance, sort_keys=True),
        dedupe_digest=dedupe_digest if dedupe_digest is not None else _hash(dedupe_key),
        content_digest=_hash(f"content:{evidence_id}"),
        body_cipher=None if purged_at is not None else "ciphertext-placeholder",
        purged_at=purged_at,
        created_at=now,
    )


async def _bump_epoch_unguarded(epoch: int) -> None:
    """Commit an out-of-band owner epoch bump outside the active tick's guard."""
    with commit_guard(None):
        async with db_engine.get_session() as bump_db:
            await bump_db.execute(
                update(RuntimeCompositionState)
                .where(RuntimeCompositionState.runtime_domain == SCHEDULER_DOMAIN)
                .values(epoch=epoch)
            )


async def _activate_scheduler_lifecycle(monkeypatch):
    set_scheduler_default(monkeypatch, True)
    runtime_lifecycle.managed = True
    runtime_lifecycle.closing = False
    runtime_lifecycle.scheduler_enabled = True
    runtime_lifecycle.host = None
    runtime_lifecycle._active.clear()
    runtime_lifecycle._last_attempt.clear()
    runtime_lifecycle._notified.clear()
    status = await runtime_lifecycle.activate(SCHEDULER_DOMAIN)
    assert status["state"] == "active"


async def _teardown_scheduler_lifecycle():
    shutdown_scheduler()
    runtime_lifecycle._active.clear()
    runtime_lifecycle._last_attempt.clear()
    runtime_lifecycle._notified.clear()
    runtime_lifecycle.managed = False
    runtime_lifecycle.closing = False


def _init_paused_scheduler():
    """Start the real scheduler to inspect/invoke registered jobs without stray timer fires."""
    scheduler = init_scheduler()
    assert scheduler is not None
    scheduler.pause()
    return scheduler


async def test_init_scheduler_registers_both_jobs_with_expected_triggers(
    service_db,  # noqa: F811
    monkeypatch,
):
    set_scheduler_default(monkeypatch, True)
    scheduler = _init_paused_scheduler()
    try:
        assert scheduler is not None
        nightly = scheduler.get_job(nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID)
        triage = scheduler.get_job(connector_triage_job.CONNECTOR_TRIAGE_JOB_ID)
        assert nightly is not None
        assert triage is not None
        assert isinstance(nightly.trigger, CronTrigger)
        assert isinstance(triage.trigger, IntervalTrigger)
        assert triage.trigger.interval.total_seconds() == 10 * 60
        assert nightly.coalesce is True and nightly.max_instances == 1
        assert triage.coalesce is True and triage.max_instances == 1
        assert nightly.id in SCHEDULER_GATED_JOBS
        assert triage.id in SCHEDULER_GATED_JOBS
    finally:
        shutdown_scheduler()


async def test_nightly_judgment_rules_sweeps_active_sessions_without_inference(
    service_db,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(auth_service, "local_no_login_active", lambda: False)
    start_dt = datetime(2026, 12, 20, 2, 30, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)

        observed_grants: list[tuple[AuthorityGrant, ...]] = []
        real_draft = nightly_rules_job.draft_nightly_judgment_rules

        async def _spy_draft(**kwargs):
            principal = get_current_trust_principal()
            observed_grants.append(tuple(principal.grants) if principal is not None else ())
            return await real_draft(**kwargs)

        monkeypatch.setattr(nightly_rules_job, "draft_nightly_judgment_rules", _spy_draft)

        async with db_engine.get_session() as db:
            db.add(_make_session(session_id="sess-active", principal_id="op-active", now=now))
            db.add(
                _make_session(
                    session_id="sess-revoked",
                    principal_id="op-revoked",
                    now=now,
                    revoked_at=now - timedelta(minutes=5),
                )
            )
            db.add(
                _make_session(
                    session_id="sess-expired",
                    principal_id="op-expired",
                    now=now,
                    idle_delta=timedelta(minutes=-1),
                )
            )
            db.add(
                _make_session(
                    session_id="sess-tombstone",
                    principal_id="op-tombstone",
                    now=now,
                    is_bearer_tombstone=True,
                )
            )
            db.add(
                _make_session(
                    session_id="sess-replaced",
                    principal_id="op-replaced",
                    now=now,
                    replaced_by_id="sess-active",
                )
            )
            # Stale local-no-login root session must be excluded when local_no_login_active() is False.
            db.add(
                _make_session(
                    session_id="sess-stale-local-root",
                    principal_id="op-local-root",
                    now=now,
                    token_hash=auth_service.LOCAL_ROOT_TOKEN_MARKER,
                    idle_expires_at=datetime(2999, 1, 1, tzinfo=timezone.utc),
                    absolute_expires_at=datetime(2999, 1, 1, tzinfo=timezone.utc),
                )
            )
            for sess_id, principal in (
                ("sess-active", "op-active"),
                ("sess-revoked", "op-revoked"),
                ("sess-expired", "op-expired"),
                ("sess-tombstone", "op-tombstone"),
                ("sess-replaced", "op-replaced"),
                ("sess-stale-local-root", "op-local-root"),
            ):
                for idx in range(2):
                    db.add(
                        ApprovalRequest(
                            owner_principal_id=principal,
                            operator_session_id=sess_id,
                            tool_name="shell_exec",
                            status="denied",
                            fingerprint=f"fp-{sess_id}-{idx}",
                            summary="Denied risky command",
                        )
                    )

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = _init_paused_scheduler()
        try:
            job = scheduler.get_job(nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID)
            assert job is not None
            await job.func()
        finally:
            await _teardown_scheduler_lifecycle()

        assert len(observed_grants) == 1
        assert AuthorityGrant.MODEL_INFERENCE not in observed_grants[0]

        async with db_engine.get_session() as db:
            episodes = (
                await db.execute(
                    select(MemoryEpisode).where(
                        MemoryEpisode.source_tool_name == _JUDGMENT_RULE_TOOL_NAME
                    )
                )
            ).scalars().all()
            assert len(episodes) == 1
            assert episodes[0].session_id == "sess-active"
            payload = json.loads(episodes[0].content)
            assert payload["status"] == JudgmentRuleStatus.PENDING_REVIEW.value
            assert payload["auto_activated"] is False
            assert payload["active_memory_id"] is None

            procedural = (
                await db.execute(select(Memory).where(Memory.kind == MemoryKind.procedural))
            ).scalars().all()
            assert procedural == []

            audit_rows = (
                await db.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.tool_name == nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_succeeded",
                    )
                    .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
                )
            ).scalars().all()
            assert len(audit_rows) == 1
            details = json.loads(audit_rows[0].details_json)
            assert details["sessions_checked"] == 1
            assert details["drafts_count"] == 1
            assert details["allow_model_inference"] is False


async def test_nightly_judgment_rules_respects_tick_fencing(
    service_db,  # noqa: F811
    monkeypatch,
):
    start_dt = datetime(2026, 12, 20, 2, 30, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)

        async with db_engine.get_session() as db:
            db.add(_make_session(session_id="sess-fenced", principal_id="op-fenced", now=now))
            for idx in range(2):
                db.add(
                    ApprovalRequest(
                        owner_principal_id="op-fenced",
                        operator_session_id="sess-fenced",
                        tool_name="shell_exec",
                        status="denied",
                        fingerprint=f"fp-fence-{idx}",
                        summary="Denied command",
                    )
                )

        real_draft = nightly_rules_job.draft_nightly_judgment_rules
        events: list[str] = []

        async def _bump_epoch_then_draft(**kwargs):
            await _bump_epoch_unguarded(99)
            events.append("bumped")
            result = await real_draft(**kwargs)
            events.append("draft_returned")
            return result

        monkeypatch.setattr(nightly_rules_job, "draft_nightly_judgment_rules", _bump_epoch_then_draft)

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = _init_paused_scheduler()
        try:
            job = scheduler.get_job(nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID)
            assert job is not None
            await job.func()
        finally:
            await _teardown_scheduler_lifecycle()

        # Bump ran and real_draft raised LifecycleFenced before returning.
        assert events == ["bumped"]

        async with db_engine.get_session() as db:
            state = (
                await db.execute(
                    select(RuntimeCompositionState).where(
                        RuntimeCompositionState.runtime_domain == SCHEDULER_DOMAIN
                    )
                )
            ).scalar_one()
            assert state.epoch == 99

            episodes = (
                await db.execute(
                    select(MemoryEpisode).where(
                        MemoryEpisode.source_tool_name == _JUDGMENT_RULE_TOOL_NAME
                    )
                )
            ).scalars().all()
            assert episodes == []

            blocked = (
                await db.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.tool_name == nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_blocked",
                    )
                    .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
                )
            ).scalars().all()
            assert len(blocked) == 1
            assert json.loads(blocked[0].details_json)["reason"] == "composition_dependency_changed"


async def test_nightly_judgment_rules_post_commit_audit_survives_epoch_bump(
    service_db,  # noqa: F811
    monkeypatch,
):
    """Epoch bump AFTER draft commit must not raise LifecycleFenced on the audit write."""
    from src.memory import dreaming_promotion

    start_dt = datetime(2026, 12, 20, 2, 30, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)

        async with db_engine.get_session() as db:
            db.add(_make_session(session_id="sess-post", principal_id="op-post", now=now))
            for idx in range(2):
                db.add(
                    ApprovalRequest(
                        owner_principal_id="op-post",
                        operator_session_id="sess-post",
                        tool_name="shell_exec",
                        status="denied",
                        fingerprint=f"fp-post-{idx}",
                        summary="Denied command",
                    )
                )

        real_log_event = dreaming_promotion.audit_repository.log_event
        audit_called = False

        async def _bump_then_log(**kwargs):
            nonlocal audit_called
            audit_called = True
            await _bump_epoch_unguarded(123)
            return await real_log_event(**kwargs)

        monkeypatch.setattr(dreaming_promotion.audit_repository, "log_event", _bump_then_log)

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = _init_paused_scheduler()
        try:
            job = scheduler.get_job(nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID)
            assert job is not None
            await job.func()
        finally:
            await _teardown_scheduler_lifecycle()

        assert audit_called is True
        async with db_engine.get_session() as db:
            episodes = (
                await db.execute(
                    select(MemoryEpisode).where(
                        MemoryEpisode.source_tool_name == _JUDGMENT_RULE_TOOL_NAME
                    )
                )
            ).scalars().all()
            assert len(episodes) == 1

            created_audit = (
                await db.execute(
                    select(AuditEvent).where(AuditEvent.event_type == "judgment_rule_drafts_created")
                )
            ).scalars().all()
            assert len(created_audit) == 1

            blocked = (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.tool_name == nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_blocked",
                    )
                )
            ).scalars().all()
            assert blocked == []


async def test_connector_triage_ingests_idempotently_and_honors_quiet_hours(
    service_db,  # noqa: F811
    monkeypatch,
):
    from config.settings import settings

    monkeypatch.setattr(settings, "user_timezone", "UTC")
    monkeypatch.setattr(auth_service, "local_no_login_active", lambda: False)
    start_dt = datetime(2026, 12, 20, 4, 30, tzinfo=timezone.utc)
    expected_release = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)

        async with db_engine.get_session() as db:
            db.add(
                _make_session(
                    session_id="sess-op-1",
                    principal_id="op-1",
                    now=now,
                    idle_delta=timedelta(hours=12),
                )
            )
            db.add(
                _make_session(
                    session_id="sess-op-2",
                    principal_id="op-2",
                    now=now,
                    idle_delta=timedelta(hours=12),
                )
            )
            db.add(
                _make_session(
                    session_id="sess-op-revoked",
                    principal_id="op-revoked",
                    now=now,
                    revoked_at=now - timedelta(minutes=2),
                )
            )
            db.add(
                _make_session(
                    session_id="sess-stale-local-root",
                    principal_id="op-local-root",
                    now=now,
                    token_hash=auth_service.LOCAL_ROOT_TOKEN_MARKER,
                    idle_expires_at=datetime(2999, 1, 1, tzinfo=timezone.utc),
                    absolute_expires_at=datetime(2999, 1, 1, tzinfo=timezone.utc),
                )
            )
            db.add(
                _make_evidence(
                    evidence_id="ev-slack-1",
                    owner_principal_id="op-1",
                    connector_id="slack",
                    connection_id="conn-slack",
                    capability_id="slack.messages.read",
                    provenance={"workspace": "T_ACME", "channel": "C123"},
                    dedupe_key="slack:C123:1",
                    now=now,
                )
            )
            db.add(
                _make_evidence(
                    evidence_id="ev-m365-1",
                    owner_principal_id="op-1",
                    connector_id="m365",
                    connection_id="conn-m365",
                    capability_id="m365.mail.read",
                    provenance={"tenant_id": "tenant-1", "item_id": "msg-1"},
                    dedupe_key="m365:tenant-1:msg-1",
                    now=now,
                )
            )
            db.add(
                _make_evidence(
                    evidence_id="ev-gmail-1",
                    owner_principal_id="op-1",
                    connector_id="gmail",
                    connection_id="conn-gmail",
                    capability_id="gmail.messages.read",
                    provenance={"label": "INBOX", "message_key": "gm-1"},
                    dedupe_key="gmail:gm-1",
                    now=now,
                )
            )
            # Second active owner with its own evidence verifies cross-owner isolation.
            db.add(
                _make_evidence(
                    evidence_id="ev-op2-slack",
                    owner_principal_id="op-2",
                    connector_id="slack",
                    connection_id="conn-slack-2",
                    capability_id="slack.messages.read",
                    provenance={"workspace": "T_OTHER", "channel": "C99"},
                    dedupe_key="slack:op2:1",
                    now=now,
                )
            )
            # Purged, unsupported connector, revoked owner, and stale local-root rows excluded.
            db.add(
                _make_evidence(
                    evidence_id="ev-slack-purged",
                    owner_principal_id="op-1",
                    connector_id="slack",
                    connection_id="conn-slack",
                    capability_id="slack.messages.read",
                    provenance={"workspace": "T_ACME", "channel": "C123"},
                    dedupe_key="slack:purged",
                    now=now,
                    purged_at=now - timedelta(minutes=1),
                )
            )
            db.add(
                _make_evidence(
                    evidence_id="ev-github-ignored",
                    owner_principal_id="op-1",
                    connector_id="github",
                    connection_id="conn-gh",
                    capability_id="github.issues.read",
                    provenance={"repo": "org/repo"},
                    dedupe_key="github:ignored",
                    now=now,
                )
            )
            db.add(
                _make_evidence(
                    evidence_id="ev-revoked-owner",
                    owner_principal_id="op-revoked",
                    connector_id="slack",
                    connection_id="conn-slack-rev",
                    capability_id="slack.messages.read",
                    provenance={"workspace": "T_REV", "channel": "C9"},
                    dedupe_key="slack:revoked",
                    now=now,
                )
            )
            db.add(
                _make_evidence(
                    evidence_id="ev-local-root",
                    owner_principal_id="op-local-root",
                    connector_id="slack",
                    connection_id="conn-slack-lr",
                    capability_id="slack.messages.read",
                    provenance={"workspace": "T_LR", "channel": "C1"},
                    dedupe_key="slack:local-root",
                    now=now,
                )
            )

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = _init_paused_scheduler()
        try:
            job = scheduler.get_job(connector_triage_job.CONNECTOR_TRIAGE_JOB_ID)
            assert job is not None
            await job.func()
            await job.func()

            clock.advance(7.5 * 3600)
            daytime_now = clock.now(timezone.utc)
            async with db_engine.get_session() as db:
                db.add(
                    _make_evidence(
                        evidence_id="ev-gmail-day",
                        owner_principal_id="op-1",
                        connector_id="gmail",
                        connection_id="conn-gmail",
                        capability_id="gmail.messages.read",
                        provenance={"label": "INBOX", "message_key": "gm-day"},
                        dedupe_key="gmail:gm-day",
                        now=daytime_now,
                    )
                )
            await job.func()
        finally:
            await _teardown_scheduler_lifecycle()

        async with db_engine.get_session() as db:
            rows = (
                await db.execute(
                    select(GuardianInboxDisposition).where(
                        GuardianInboxDisposition.source_kind
                        == connector_triage_job.CONNECTOR_TRIAGE_SOURCE_KIND
                    )
                )
            ).scalars().all()
            assert len(rows) == 5

            op1_rows = [row for row in rows if row.owner_principal_id == "op-1"]
            op2_rows = [row for row in rows if row.owner_principal_id == "op-2"]
            assert len(op1_rows) == 4
            assert all(row.owner_session_id == "sess-op-1" for row in op1_rows)
            assert len(op2_rows) == 1
            assert op2_rows[0].owner_session_id == "sess-op-2"
            assert op2_rows[0].source_digest == _hash("slack:op2:1")

            by_digest = {row.source_digest: row for row in op1_rows}
            for key in ("slack:C123:1", "m365:tenant-1:msg-1", "gmail:gm-1"):
                row = by_digest[_hash(key)]
                assert row.state == "snoozed"
                assert _aware(row.snoozed_until) == expected_release

            day_row = by_digest[_hash("gmail:gm-day")]
            assert day_row.state == "pending"
            assert day_row.snoozed_until is None

            audit_rows = (
                await db.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.tool_name == connector_triage_job.CONNECTOR_TRIAGE_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_succeeded",
                    )
                    .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
                )
            ).scalars().all()
            assert len(audit_rows) == 3
            parsed = [json.loads(item.details_json) for item in audit_rows]
            assert [item["inserted_count"] for item in parsed] == [4, 0, 1]
            assert [item["deferred_count"] for item in parsed] == [4, 0, 0]
            assert [item["immediate_count"] for item in parsed] == [0, 0, 1]

            sample_id = op1_rows[0].id

        # apply_action must fail closed for connector_triage items.
        with pytest.raises(InboxError) as exc_info:
            await apply_action(
                owner_principal_id="op-1",
                owner_session_id="sess-op-1",
                item_id=sample_id,
                action="dismiss",
                expected_revision=1,
                idempotency_key="dismiss-triage-fail-closed-1",
            )
        assert exc_info.value.code == "unsupported_source_kind"
        assert exc_info.value.status_code == 409


async def test_connector_triage_drains_more_than_50_unpurged_rows(
    service_db,  # noqa: F811
    monkeypatch,
):
    from config.settings import settings

    monkeypatch.setattr(settings, "user_timezone", "UTC")
    start_dt = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)
        async with db_engine.get_session() as db:
            db.add(_make_session(session_id="sess-bulk", principal_id="op-bulk", now=now))
            for idx in range(55):
                db.add(
                    _make_evidence(
                        evidence_id=f"ev-bulk-{idx:03d}",
                        owner_principal_id="op-bulk",
                        connector_id="slack",
                        connection_id="conn-slack",
                        capability_id="slack.messages.read",
                        provenance={"workspace": "T_BULK", "channel": "C1"},
                        dedupe_key=f"bulk:{idx:03d}",
                        now=now + timedelta(seconds=idx),
                    )
                )

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = _init_paused_scheduler()
        try:
            job = scheduler.get_job(connector_triage_job.CONNECTOR_TRIAGE_JOB_ID)
            assert job is not None
            await job.func()
            await job.func()
        finally:
            await _teardown_scheduler_lifecycle()

        async with db_engine.get_session() as db:
            rows = (
                await db.execute(
                    select(GuardianInboxDisposition).where(
                        GuardianInboxDisposition.owner_principal_id == "op-bulk",
                        GuardianInboxDisposition.source_kind
                        == connector_triage_job.CONNECTOR_TRIAGE_SOURCE_KIND,
                    )
                )
            ).scalars().all()
            assert len(rows) == 55
            digests = {row.source_digest for row in rows}
            for idx in range(50, 55):
                assert _hash(f"bulk:{idx:03d}") in digests

            audit_rows = (
                await db.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.tool_name == connector_triage_job.CONNECTOR_TRIAGE_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_succeeded",
                    )
                    .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
                )
            ).scalars().all()
            parsed = [json.loads(item.details_json) for item in audit_rows]
            assert [item["inserted_count"] for item in parsed] == [55, 0]
            assert [item["immediate_count"] for item in parsed] == [55, 0]
            assert [item["deferred_count"] for item in parsed] == [0, 0]


async def test_connector_triage_scopes_dedupe_by_connection_and_capability(
    service_db,  # noqa: F811
    monkeypatch,
):
    from config.settings import settings

    monkeypatch.setattr(settings, "user_timezone", "UTC")
    start_dt = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    shared_digest = _hash("shared-digest-value")
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)
        async with db_engine.get_session() as db:
            db.add(_make_session(session_id="sess-scope", principal_id="op-scope", now=now))
            db.add(
                _make_evidence(
                    evidence_id="ev-conn-a",
                    owner_principal_id="op-scope",
                    connector_id="slack",
                    connection_id="conn-a",
                    capability_id="slack.messages.read",
                    provenance={"workspace": "T_A", "channel": "C1"},
                    dedupe_key="ignored",
                    dedupe_digest=shared_digest,
                    now=now,
                )
            )
            db.add(
                _make_evidence(
                    evidence_id="ev-conn-b",
                    owner_principal_id="op-scope",
                    connector_id="m365",
                    connection_id="conn-b",
                    capability_id="m365.mail.read",
                    provenance={"tenant_id": "T_B", "item_id": "msg-1"},
                    dedupe_key="ignored",
                    dedupe_digest=shared_digest,
                    now=now,
                )
            )

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = _init_paused_scheduler()
        try:
            job = scheduler.get_job(connector_triage_job.CONNECTOR_TRIAGE_JOB_ID)
            assert job is not None
            await job.func()
            await job.func()
        finally:
            await _teardown_scheduler_lifecycle()

        async with db_engine.get_session() as db:
            rows = (
                await db.execute(
                    select(GuardianInboxDisposition).where(
                        GuardianInboxDisposition.owner_principal_id == "op-scope",
                        GuardianInboxDisposition.source_kind
                        == connector_triage_job.CONNECTOR_TRIAGE_SOURCE_KIND,
                    )
                )
            ).scalars().all()
            assert len(rows) == 2
            expected_ids = {
                connector_triage_job.connector_triage_source_id(
                    "slack", "conn-a", "slack.messages.read", shared_digest
                ),
                connector_triage_job.connector_triage_source_id(
                    "m365", "conn-b", "m365.mail.read", shared_digest
                ),
            }
            assert {row.source_id for row in rows} == expected_ids


async def test_connector_triage_respects_tick_fencing(
    service_db,  # noqa: F811
    monkeypatch,
):
    from config.settings import settings

    monkeypatch.setattr(settings, "user_timezone", "UTC")
    start_dt = datetime(2026, 12, 20, 4, 30, tzinfo=timezone.utc)
    with use_fake_clock(start=start_dt.timestamp()) as clock:
        now = clock.now(timezone.utc)

        async with db_engine.get_session() as db:
            db.add(_make_session(session_id="sess-fenced-triage", principal_id="op-fence-t", now=now))
            db.add(
                _make_evidence(
                    evidence_id="ev-slack-fenced",
                    owner_principal_id="op-fence-t",
                    connector_id="slack",
                    connection_id="conn-slack",
                    capability_id="slack.messages.read",
                    provenance={"workspace": "T_ACME", "channel": "C1"},
                    dedupe_key="slack:fenced",
                    now=now,
                )
            )

        real_persist = connector_triage_job._persist_triage_batch
        events: list[str] = []

        async def _bump_then_persist(db, **kwargs):
            await _bump_epoch_unguarded(77)
            events.append("bumped")
            result = await real_persist(db, **kwargs)
            events.append("persist_returned")
            return result

        monkeypatch.setattr(connector_triage_job, "_persist_triage_batch", _bump_then_persist)

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = _init_paused_scheduler()
        try:
            job = scheduler.get_job(connector_triage_job.CONNECTOR_TRIAGE_JOB_ID)
            assert job is not None
            await job.func()
        finally:
            await _teardown_scheduler_lifecycle()

        # real_persist added the row and returned; the fenced commit guard rejected the commit.
        assert events == ["bumped", "persist_returned"]

        async with db_engine.get_session() as db:
            state = (
                await db.execute(
                    select(RuntimeCompositionState).where(
                        RuntimeCompositionState.runtime_domain == SCHEDULER_DOMAIN
                    )
                )
            ).scalar_one()
            assert state.epoch == 77

            rows = (
                await db.execute(
                    select(GuardianInboxDisposition).where(
                        GuardianInboxDisposition.source_kind
                        == connector_triage_job.CONNECTOR_TRIAGE_SOURCE_KIND
                    )
                )
            ).scalars().all()
            assert rows == []

            blocked = (
                await db.execute(
                    select(AuditEvent)
                    .where(
                        AuditEvent.tool_name == connector_triage_job.CONNECTOR_TRIAGE_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_blocked",
                    )
                    .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
                )
            ).scalars().all()
            assert len(blocked) == 1
            assert json.loads(blocked[0].details_json)["reason"] == "composition_dependency_changed"

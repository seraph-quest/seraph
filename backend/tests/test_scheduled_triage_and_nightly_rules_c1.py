"""Journey tests for scheduled nightly judgment-rule drafting (#1314) and
quiet-hours connector triage ingest (#1683).

Exercises the real ``init_scheduler()`` registration, ``runtime_lifecycle``
activation/fencing, ``fake_clock``, and per-test SQLite ``service_db`` with zero
model inference and zero outbound writes.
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
from src.db import engine as db_engine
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
    idle_delta: timedelta = timedelta(hours=2),
    absolute_delta: timedelta = timedelta(days=1),
    revoked_at: datetime | None = None,
    replaced_by_id: str | None = None,
    is_bearer_tombstone: bool = False,
) -> OperatorSession:
    return OperatorSession(
        id=session_id,
        token_hash=_hash(f"token:{session_id}"),
        principal_id=principal_id,
        created_at=now - timedelta(minutes=10),
        last_seen_at=now - timedelta(minutes=1),
        idle_expires_at=now + idle_delta,
        absolute_expires_at=now + absolute_delta,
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
        dedupe_digest=_hash(dedupe_key),
        content_digest=_hash(f"content:{evidence_id}"),
        body_cipher=None if purged_at is not None else "ciphertext-placeholder",
        purged_at=purged_at,
        created_at=now,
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


async def test_init_scheduler_registers_both_jobs_with_expected_triggers(
    service_db,  # noqa: F811
    monkeypatch,
):
    set_scheduler_default(monkeypatch, True)
    scheduler = init_scheduler()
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
            db.add(
                _make_session(
                    session_id="sess-active",
                    principal_id="op-active",
                    now=now,
                )
            )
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
            for sess_id, principal in (
                ("sess-active", "op-active"),
                ("sess-revoked", "op-revoked"),
                ("sess-expired", "op-expired"),
                ("sess-tombstone", "op-tombstone"),
                ("sess-replaced", "op-replaced"),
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
        scheduler = init_scheduler()
        try:
            job = scheduler.get_job(nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID)
            assert job is not None
            await job.func()
        finally:
            await _teardown_scheduler_lifecycle()

        # Only the active session was swept, and with zero model-inference grants.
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

            # Never auto-adopted into procedural Memory.
            procedural = (
                await db.execute(select(Memory).where(Memory.kind == MemoryKind.procedural))
            ).scalars().all()
            assert procedural == []

            audit_rows = (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.tool_name == nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_succeeded",
                    )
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

        async def _bump_epoch_then_draft(**kwargs):
            async with db_engine.get_session() as bump_db:
                await bump_db.execute(
                    update(RuntimeCompositionState)
                    .where(RuntimeCompositionState.runtime_domain == SCHEDULER_DOMAIN)
                    .values(epoch=99)
                )
            return await real_draft(**kwargs)

        monkeypatch.setattr(nightly_rules_job, "draft_nightly_judgment_rules", _bump_epoch_then_draft)

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = init_scheduler()
        try:
            job = scheduler.get_job(nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID)
            assert job is not None
            await job.func()
        finally:
            await _teardown_scheduler_lifecycle()

        async with db_engine.get_session() as db:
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
                    select(AuditEvent).where(
                        AuditEvent.tool_name == nightly_rules_job.NIGHTLY_JUDGMENT_RULES_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_blocked",
                    )
                )
            ).scalars().all()
            assert len(blocked) == 1
            assert json.loads(blocked[0].details_json)["reason"] == "composition_dependency_changed"


async def test_connector_triage_ingests_idempotently_and_honors_quiet_hours(
    service_db,  # noqa: F811
    monkeypatch,
):
    from config.settings import settings

    monkeypatch.setattr(settings, "user_timezone", "UTC")
    # 04:30 UTC is inside default quiet hours (22:00-08:00 UTC).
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
                    session_id="sess-op-revoked",
                    principal_id="op-revoked",
                    now=now,
                    revoked_at=now - timedelta(minutes=2),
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
            # Purged, unsupported connector, and revoked owner rows must all be excluded.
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

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = init_scheduler()
        try:
            job = scheduler.get_job(connector_triage_job.CONNECTOR_TRIAGE_JOB_ID)
            assert job is not None
            await job.func()
            # Second run must be completely idempotent (zero duplicate rows).
            await job.func()

            # Advance 7.5h outside quiet hours (12:00 UTC); a new item arrives as immediate/pending.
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
            assert len(rows) == 4
            assert all(row.owner_principal_id == "op-1" for row in rows)
            assert all(row.owner_session_id == "sess-op-1" for row in rows)

            by_digest = {row.source_digest: row for row in rows}
            for key in ("slack:C123:1", "m365:tenant-1:msg-1", "gmail:gm-1"):
                row = by_digest[_hash(key)]
                assert row.state == "snoozed"
                assert _aware(row.snoozed_until) == expected_release

            day_row = by_digest[_hash("gmail:gm-day")]
            assert day_row.state == "pending"
            assert day_row.snoozed_until is None

            audit_rows = (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.tool_name == connector_triage_job.CONNECTOR_TRIAGE_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_succeeded",
                    )
                )
            ).scalars().all()
            assert len(audit_rows) == 3
            counts = [json.loads(item.details_json)["inserted_count"] for item in audit_rows]
            assert counts == [3, 0, 1]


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

        async def _bump_then_persist(db, **kwargs):
            await db.execute(
                update(RuntimeCompositionState)
                .where(RuntimeCompositionState.runtime_domain == SCHEDULER_DOMAIN)
                .values(epoch=77)
            )
            return await real_persist(db, **kwargs)

        monkeypatch.setattr(connector_triage_job, "_persist_triage_batch", _bump_then_persist)

        await _activate_scheduler_lifecycle(monkeypatch)
        scheduler = init_scheduler()
        try:
            job = scheduler.get_job(connector_triage_job.CONNECTOR_TRIAGE_JOB_ID)
            assert job is not None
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
            assert rows == []

            blocked = (
                await db.execute(
                    select(AuditEvent).where(
                        AuditEvent.tool_name == connector_triage_job.CONNECTOR_TRIAGE_JOB_ID,
                        AuditEvent.event_type == "scheduler_job_blocked",
                    )
                )
            ).scalars().all()
            assert len(blocked) == 1
            assert json.loads(blocked[0].details_json)["reason"] == "composition_dependency_changed"

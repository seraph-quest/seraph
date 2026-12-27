"""Scheduled quiet-hours connector triage ingest job (#1683).

Normalizes unpurged ``ConnectorEvidence`` metadata rows for Slack, M365, and
Gmail per active operator session owner using ``ingest_connector_triage_items``
and idempotently persists candidates into ``GuardianInboxDisposition``.

Non-urgent items arriving during quiet hours are stored with
``state="snoozed"`` and ``snoozed_until=candidate.deferred_until`` so they are
never delivered early. Never selects ``body_cipher``, performs zero outbound
writes, and performs zero model inference.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum
import logging
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, exists, literal, or_, select as sa_select
from sqlmodel import col, select

from config.settings import settings
from src.audit.runtime import log_scheduler_job_event
from src.auth.service import _aware, list_active_operator_sessions
from src.db.engine import get_session
from src.db.models import (
    ConnectorEvidence,
    Goal,
    GuardianInboxDisposition,
)
from src.goals.repository import deserialize_admission_budget
from src.guardian.inbox import CONNECTOR_TRIAGE_SOURCE_KIND
from src.memory.dreaming_promotion import (
    JudgmentRuleEffect,
    evaluate_active_judgment_rules,
)
from src.runtime_plugins.lifecycle import (
    LifecycleBlocked,
    assert_tick_fence,
    current_tick,
    fenced_step,
)
from src.utils.clock import get_clock
from src.work_board.repository import _begin_sqlite_immediate
from src.work_board.triage import (
    QuietHoursPolicy,
    TriageCandidate,
    TriageDisposition,
    TriageSourceConnector,
    TriageUrgency,
    ingest_connector_triage_items,
)

logger = logging.getLogger(__name__)

CONNECTOR_TRIAGE_JOB_ID = "connector_triage_ingest"
CONNECTOR_TRIAGE_INTERVAL_MINUTES = 10
CONNECTOR_TRIAGE_TTL_DAYS = 7
CONNECTOR_TRIAGE_BATCH_SIZE = 50
CONNECTOR_TRIAGE_MAX_BATCHES_PER_OWNER = 10
_SUPPORTED_CONNECTORS: tuple[str, ...] = tuple(connector.value for connector in TriageSourceConnector)


class _DispositionState(str, Enum):
    """Persisted ``GuardianInboxDisposition.state`` values for connector triage."""

    PENDING = "pending"
    SNOOZED = "snoozed"


def _safe_timezone_name(raw_tz: str | None) -> str:
    candidate = str(raw_tz or "").strip()
    if candidate:
        try:
            ZoneInfo(candidate)
            return candidate
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "%s: invalid user_timezone %r — falling back to UTC",
                CONNECTOR_TRIAGE_JOB_ID,
                candidate,
            )
    return "UTC"


def connector_triage_source_id(
    connector_id: str,
    connection_id: str,
    capability_id: str,
    dedupe_digest: str,
) -> str:
    """Build the owner-scoped, connection/capability-scoped inbox source ID."""
    return f"connector-triage:{connector_id}:{connection_id}:{capability_id}:{dedupe_digest}"


def _candidate_source_id(candidate: TriageCandidate) -> str:
    return connector_triage_source_id(
        candidate.connector_id.value,
        candidate.connection_id,
        candidate.capability_id,
        candidate.dedupe_digest,
    )


def load_owner_quiet_hours_policy(
    *,
    owner_principal_id: str,
    owner_session_id: str,
    stored_quiet_hours: tuple[int, int] | None = None,
    timezone_name: str | None = None,
) -> QuietHoursPolicy:
    """Load the owner's quiet-hours policy, falling back to user_timezone 22:00-08:00 when unset."""
    _ = (owner_principal_id, owner_session_id)
    tz_name = _safe_timezone_name(timezone_name or getattr(settings, "user_timezone", "UTC"))
    if stored_quiet_hours is not None:
        start_hour, end_hour = stored_quiet_hours
        if 0 <= int(start_hour) <= 23 and 0 <= int(end_hour) <= 23:
            return QuietHoursPolicy(
                timezone_name=tz_name,
                start_hour=int(start_hour),
                end_hour=int(end_hour),
            )
    return QuietHoursPolicy(timezone_name=tz_name)


async def _read_owner_quiet_hours(
    *,
    owner_principal_id: str,
    owner_session_id: str,
) -> tuple[tuple[int, int] | None, str | None]:
    """Read per-owner stored quiet hours from active Goal admission budgets when present."""
    async with get_session() as db:
        goals = (
            await db.execute(
                select(Goal)
                .where(
                    col(Goal.owner_principal_id) == owner_principal_id,
                    col(Goal.owner_session_id) == owner_session_id,
                    col(Goal.admission_budget_json).is_not(None),
                )
                .order_by(col(Goal.updated_at).desc(), col(Goal.id).asc())
                .limit(20)
            )
        ).scalars().all()
    for goal in goals:
        if str(getattr(goal.status, "value", goal.status) or "") != "active":
            continue
        budget = deserialize_admission_budget(goal)
        if budget is None:
            continue
        start = getattr(budget, "quiet_hours_start", None)
        end = getattr(budget, "quiet_hours_end", None)
        tz_raw = getattr(budget, "timezone", None)
        if start is not None and end is not None:
            return (int(start), int(end)), (str(tz_raw).strip() if tz_raw else None)
    return None, None


async def _fetch_pending_evidence_batch(
    db,
    *,
    owner_principal_id: str,
    cursor: tuple[datetime, str] | None,
    limit: int = CONNECTOR_TRIAGE_BATCH_SIZE,
) -> tuple[list[dict[str, Any]], tuple[datetime, str] | None]:
    """Fetch bounded unpurged evidence metadata rows not yet in inbox dispositions.

    Explicitly projects metadata columns only (never ``body_cipher``).
    """
    expected_source_id = (
        literal("connector-triage:")
        + col(ConnectorEvidence.connector_id)
        + literal(":")
        + col(ConnectorEvidence.connection_id)
        + literal(":")
        + col(ConnectorEvidence.capability_id)
        + literal(":")
        + col(ConnectorEvidence.dedupe_digest)
    )
    already_ingested = exists(
        select(literal(1)).where(
            col(GuardianInboxDisposition.owner_principal_id) == owner_principal_id,
            col(GuardianInboxDisposition.source_kind) == CONNECTOR_TRIAGE_SOURCE_KIND,
            col(GuardianInboxDisposition.source_id) == expected_source_id,
        )
    )
    stmt = (
        sa_select(
            col(ConnectorEvidence.evidence_id),
            col(ConnectorEvidence.owner_principal_id),
            col(ConnectorEvidence.connector_id),
            col(ConnectorEvidence.connection_id),
            col(ConnectorEvidence.capability_id),
            col(ConnectorEvidence.data_class),
            col(ConnectorEvidence.provenance_json),
            col(ConnectorEvidence.dedupe_digest),
            col(ConnectorEvidence.purged_at),
            col(ConnectorEvidence.created_at),
        )
        .where(
            col(ConnectorEvidence.owner_principal_id) == owner_principal_id,
            col(ConnectorEvidence.purged_at).is_(None),
            col(ConnectorEvidence.connector_id).in_(_SUPPORTED_CONNECTORS),
            ~already_ingested,
        )
        .order_by(
            col(ConnectorEvidence.created_at).asc(),
            col(ConnectorEvidence.evidence_id).asc(),
        )
        .limit(limit)
    )
    if cursor is not None:
        cursor_created_at, cursor_evidence_id = cursor
        stmt = stmt.where(
            or_(
                col(ConnectorEvidence.created_at) > cursor_created_at,
                and_(
                    col(ConnectorEvidence.created_at) == cursor_created_at,
                    col(ConnectorEvidence.evidence_id) > cursor_evidence_id,
                ),
            )
        )
    raw_rows = (await db.execute(stmt)).all()
    rows = [
        {
            "evidence_id": row[0],
            "owner_principal_id": row[1],
            "connector_id": row[2],
            "connection_id": row[3],
            "capability_id": row[4],
            "data_class": row[5],
            "provenance_json": row[6],
            "dedupe_digest": row[7],
            "purged_at": row[8],
        }
        for row in raw_rows
    ]
    next_cursor = (raw_rows[-1][9], str(raw_rows[-1][0])) if len(raw_rows) == limit else None
    return rows, next_cursor


async def _persist_triage_batch(
    db,
    *,
    owner_principal_id: str,
    owner_session_id: str,
    candidates: tuple[TriageCandidate, ...],
    now: datetime,
) -> tuple[int, int, int]:
    """Idempotently persist normalized triage candidates by scoped ``source_id``.

    Returns ``(inserted_immediate, inserted_deferred, skipped_existing)``.
    """
    if not candidates:
        return 0, 0, 0
    await _begin_sqlite_immediate(db)
    source_ids = [_candidate_source_id(item) for item in candidates]
    existing_rows = (
        await db.execute(
            select(col(GuardianInboxDisposition.source_id)).where(
                col(GuardianInboxDisposition.owner_principal_id) == owner_principal_id,
                col(GuardianInboxDisposition.source_kind) == CONNECTOR_TRIAGE_SOURCE_KIND,
                col(GuardianInboxDisposition.source_id).in_(source_ids),
            )
        )
    ).scalars().all()
    existing_source_ids = {str(source_id) for source_id in existing_rows}

    inserted_immediate = 0
    inserted_deferred = 0
    skipped = 0
    for candidate in candidates:
        source_id = _candidate_source_id(candidate)
        if source_id in existing_source_ids:
            skipped += 1
            continue
        if candidate.disposition is TriageDisposition.DEFERRED_QUIET_HOURS:
            if candidate.deferred_until is None:
                # Fail closed: never admit a deferred item without an explicit release time.
                skipped += 1
                continue
            state = _DispositionState.SNOOZED
            snoozed_until = _aware(candidate.deferred_until)
            expires_at = snoozed_until + timedelta(days=CONNECTOR_TRIAGE_TTL_DAYS)
        else:
            state = _DispositionState.PENDING
            snoozed_until = None
            expires_at = now + timedelta(days=CONNECTOR_TRIAGE_TTL_DAYS)

        db.add(
            GuardianInboxDisposition(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                source_kind=CONNECTOR_TRIAGE_SOURCE_KIND,
                source_id=source_id,
                source_digest=candidate.dedupe_digest,
                goal_id="",
                goal_revision=1,
                watch_id=f"{candidate.connector_id.value}:{candidate.connection_id}",
                plan_revision=1,
                state=state.value,
                revision=1,
                snoozed_until=snoozed_until,
                expires_at=expires_at,
                created_at=now,
                updated_at=now,
            )
        )
        existing_source_ids.add(source_id)
        if candidate.disposition is TriageDisposition.DEFERRED_QUIET_HOURS:
            inserted_deferred += 1
        else:
            inserted_immediate += 1

    return inserted_immediate, inserted_deferred, skipped


async def run_connector_triage() -> dict[str, int]:
    """Ingest unpurged Slack, M365, and Gmail evidence into inbox dispositions."""
    logger.info("%s started", CONNECTOR_TRIAGE_JOB_ID)
    started_at = get_clock().perf_counter()
    now = get_clock().now(timezone.utc)

    owners_checked = 0
    inserted_count = 0
    deferred_count = 0
    immediate_count = 0
    skipped_count = 0
    failed_owners = 0

    try:
        active_sessions = await list_active_operator_sessions(now)
        active_owners: list[tuple[str, str, str | None]] = []
        seen_principals: set[str] = set()
        for session_id, principal_id, identity_id in active_sessions:
            if principal_id in seen_principals:
                continue
            seen_principals.add(principal_id)
            active_owners.append((principal_id, session_id, identity_id))

        if not active_owners:
            await log_scheduler_job_event(
                job_name=CONNECTOR_TRIAGE_JOB_ID,
                outcome="skipped",
                details={
                    "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                    "reason": "no_active_sessions",
                },
            )
            return {
                "owners_checked": 0,
                "inserted_count": 0,
                "immediate_count": 0,
                "deferred_count": 0,
                "skipped_count": 0,
                "failed_owners": 0,
            }

        for owner_principal_id, owner_session_id, owner_identity_id in active_owners:
            try:
                owners_checked += 1
                stored_hours, stored_tz = await _read_owner_quiet_hours(
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                )
                if stored_hours is not None or stored_tz is not None:
                    policy = load_owner_quiet_hours_policy(
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                        stored_quiet_hours=stored_hours,
                        timezone_name=stored_tz,
                    )
                else:
                    policy = load_owner_quiet_hours_policy(
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                    )
                cursor: tuple[datetime, str] | None = None
                for _ in range(CONNECTOR_TRIAGE_MAX_BATCHES_PER_OWNER):
                    async with get_session() as read_db:
                        evidence_rows, next_cursor = await _fetch_pending_evidence_batch(
                            read_db,
                            owner_principal_id=owner_principal_id,
                            cursor=cursor,
                        )
                    if not evidence_rows:
                        break

                    batch = ingest_connector_triage_items(
                        evidence_rows,
                        policy=policy,
                        max_items=CONNECTOR_TRIAGE_BATCH_SIZE,
                        owner_principal_id=owner_principal_id,
                    )
                    raw_candidates = (*batch.immediate, *batch.deferred)
                    skipped_count += batch.skipped_count
                    allowed_candidates: list[TriageCandidate] = []
                    for candidate in raw_candidates:
                        rule_decision = await evaluate_active_judgment_rules(
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                            owner_identity_id=owner_identity_id,
                            scope=f"triage:{CONNECTOR_TRIAGE_SOURCE_KIND}:{candidate.connector_id.value}:{candidate.connection_id}",
                            urgent=(candidate.urgency is TriageUrgency.URGENT),
                        )
                        if rule_decision.effect is JudgmentRuleEffect.SUPPRESS:
                            skipped_count += 1
                            continue
                        allowed_candidates.append(candidate)
                    candidates = tuple(allowed_candidates)
                    if candidates:
                        if current_tick() is not None:
                            async with get_session() as fence_db:
                                await assert_tick_fence(fence_db)
                        with fenced_step():
                            async with get_session() as write_db:
                                ins_imm, ins_def, skipped_existing = await _persist_triage_batch(
                                    write_db,
                                    owner_principal_id=owner_principal_id,
                                    owner_session_id=owner_session_id,
                                    candidates=candidates,
                                    now=now,
                                )
                        immediate_count += ins_imm
                        deferred_count += ins_def
                        inserted_count += ins_imm + ins_def
                        skipped_count += skipped_existing

                    if next_cursor is None:
                        break
                    cursor = next_cursor
            except LifecycleBlocked as exc:
                await log_scheduler_job_event(
                    job_name=CONNECTOR_TRIAGE_JOB_ID,
                    outcome="blocked",
                    details={
                        "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                        "reason": exc.reason_code,
                        "owners_checked": owners_checked,
                        "inserted_count": inserted_count,
                    },
                )
                raise
            except Exception:
                failed_owners += 1
                logger.exception(
                    "%s failed for owner_principal_id=%s",
                    CONNECTOR_TRIAGE_JOB_ID,
                    owner_principal_id,
                )

        outcome = "succeeded" if failed_owners == 0 else "failed"
        await log_scheduler_job_event(
            job_name=CONNECTOR_TRIAGE_JOB_ID,
            outcome=outcome,
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "owners_checked": owners_checked,
                "inserted_count": inserted_count,
                "immediate_count": immediate_count,
                "deferred_count": deferred_count,
                "skipped_count": skipped_count,
                "failed_owners": failed_owners,
            },
        )
        logger.info(
            "%s finished: owners=%d inserted=%d immediate=%d deferred=%d skipped=%d failed=%d",
            CONNECTOR_TRIAGE_JOB_ID,
            owners_checked,
            inserted_count,
            immediate_count,
            deferred_count,
            skipped_count,
            failed_owners,
        )
    except LifecycleBlocked:
        raise
    except Exception as exc:
        await log_scheduler_job_event(
            job_name=CONNECTOR_TRIAGE_JOB_ID,
            outcome="failed",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "error": str(exc),
                "owners_checked": owners_checked,
                "inserted_count": inserted_count,
            },
        )
        logger.exception("%s failed", CONNECTOR_TRIAGE_JOB_ID)
    return {
        "owners_checked": owners_checked,
        "inserted_count": inserted_count,
        "immediate_count": immediate_count,
        "deferred_count": deferred_count,
        "skipped_count": skipped_count,
        "failed_owners": failed_owners,
    }

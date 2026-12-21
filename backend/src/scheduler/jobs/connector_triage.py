"""Scheduled quiet-hours connector triage ingest job (#1683).

Normalizes unpurged ``ConnectorEvidence`` rows for Slack, M365, and Gmail per
active operator session owner using ``ingest_connector_triage_items`` and
idempotently persists candidates into ``GuardianInboxDisposition``.

Non-urgent items arriving during quiet hours are stored with
``state="snoozed"`` and ``snoozed_until=candidate.deferred_until`` so they are
never delivered early. Performs zero outbound writes and zero model inference.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum
import logging
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import or_
from sqlmodel import col, select

from config.settings import settings
from src.audit.runtime import log_scheduler_job_event
from src.db.engine import get_session
from src.db.models import (
    ConnectorEvidence,
    GuardianInboxDisposition,
    OperatorSession,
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
    ingest_connector_triage_items,
)

logger = logging.getLogger(__name__)

CONNECTOR_TRIAGE_JOB_ID = "connector_triage_ingest"
CONNECTOR_TRIAGE_SOURCE_KIND = "connector_triage"
CONNECTOR_TRIAGE_INTERVAL_MINUTES = 10
CONNECTOR_TRIAGE_TTL_DAYS = 7
_SUPPORTED_CONNECTORS: tuple[str, ...] = tuple(connector.value for connector in TriageSourceConnector)


class _DispositionState(str, Enum):
    """Persisted ``GuardianInboxDisposition.state`` values for connector triage."""

    PENDING = "pending"
    SNOOZED = "snoozed"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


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


def _is_active_session(record: OperatorSession, now: datetime) -> bool:
    """Match ``src.auth.service._find_token_record`` active-session predicate."""
    if (
        record.is_bearer_tombstone is not False
        or record.revoked_at is not None
        or record.replaced_by_id is not None
    ):
        return False
    idle_expires_at = _aware(record.idle_expires_at)
    absolute_expires_at = _aware(record.absolute_expires_at)
    return now < idle_expires_at and now < absolute_expires_at


async def _active_owner_sessions(now: datetime) -> list[tuple[str, str]]:
    """Return unique active ``(owner_principal_id, owner_session_id)`` tuples."""
    async with get_session() as db:
        records = (
            await db.execute(
                select(OperatorSession)
                .where(
                    col(OperatorSession.is_bearer_tombstone).is_(False),
                    col(OperatorSession.revoked_at).is_(None),
                    col(OperatorSession.replaced_by_id).is_(None),
                )
                .order_by(
                    col(OperatorSession.last_seen_at).desc(),
                    col(OperatorSession.created_at).desc(),
                    col(OperatorSession.id).asc(),
                )
            )
        ).scalars().all()
    owners: list[tuple[str, str]] = []
    seen_principals: set[str] = set()
    for record in records:
        if not _is_active_session(record, now):
            continue
        if record.principal_id in seen_principals:
            continue
        seen_principals.add(record.principal_id)
        owners.append((record.principal_id, record.id))
    return owners


def load_owner_quiet_hours_policy(
    *,
    owner_principal_id: str,
    owner_session_id: str,
) -> QuietHoursPolicy:
    """Load the owner's quiet-hours policy, failing closed to default 22:00-08:00."""
    _ = (owner_principal_id, owner_session_id)
    tz_name = _safe_timezone_name(getattr(settings, "user_timezone", "UTC"))
    return QuietHoursPolicy(timezone_name=tz_name)


def _candidate_source_id(candidate: TriageCandidate) -> str:
    return f"connector-triage:{candidate.connector_id.value}:{candidate.dedupe_digest}"


async def _persist_triage_batch(
    db,
    *,
    owner_principal_id: str,
    owner_session_id: str,
    candidates: tuple[TriageCandidate, ...],
    now: datetime,
) -> tuple[int, int]:
    """Idempotently persist normalized triage candidates by ``dedupe_digest``."""
    if not candidates:
        return 0, 0
    await _begin_sqlite_immediate(db)
    source_ids = [_candidate_source_id(item) for item in candidates]
    digests = [item.dedupe_digest for item in candidates]
    existing_rows = (
        await db.execute(
            select(
                GuardianInboxDisposition.source_id,
                GuardianInboxDisposition.source_digest,
            ).where(
                col(GuardianInboxDisposition.owner_principal_id) == owner_principal_id,
                col(GuardianInboxDisposition.source_kind) == CONNECTOR_TRIAGE_SOURCE_KIND,
                or_(
                    col(GuardianInboxDisposition.source_id).in_(source_ids),
                    col(GuardianInboxDisposition.source_digest).in_(digests),
                ),
            )
        )
    ).all()
    existing_source_ids = {str(row[0]) for row in existing_rows}
    existing_digests = {str(row[1]) for row in existing_rows if row[1]}

    inserted = 0
    skipped = 0
    for candidate in candidates:
        source_id = _candidate_source_id(candidate)
        if source_id in existing_source_ids or candidate.dedupe_digest in existing_digests:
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
        existing_digests.add(candidate.dedupe_digest)
        inserted += 1

    return inserted, skipped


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
        active_owners = await _active_owner_sessions(now)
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

        for owner_principal_id, owner_session_id in active_owners:
            try:
                async with get_session() as read_db:
                    evidence_rows = (
                        await read_db.execute(
                            select(ConnectorEvidence)
                            .where(
                                col(ConnectorEvidence.owner_principal_id) == owner_principal_id,
                                col(ConnectorEvidence.purged_at).is_(None),
                                col(ConnectorEvidence.connector_id).in_(_SUPPORTED_CONNECTORS),
                            )
                            .order_by(
                                col(ConnectorEvidence.created_at).asc(),
                                col(ConnectorEvidence.evidence_id).asc(),
                            )
                        )
                    ).scalars().all()
                owners_checked += 1
                if not evidence_rows:
                    continue

                policy = load_owner_quiet_hours_policy(
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                )
                batch = ingest_connector_triage_items(
                    evidence_rows,
                    policy=policy,
                    owner_principal_id=owner_principal_id,
                )
                candidates = (*batch.immediate, *batch.deferred)
                immediate_count += len(batch.immediate)
                deferred_count += len(batch.deferred)
                skipped_count += batch.skipped_count
                if not candidates:
                    continue

                if current_tick() is not None:
                    async with get_session() as fence_db:
                        await assert_tick_fence(fence_db)
                with fenced_step():
                    async with get_session() as write_db:
                        inserted, skipped_existing = await _persist_triage_batch(
                            write_db,
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                            candidates=candidates,
                            now=now,
                        )
                inserted_count += inserted
                skipped_count += skipped_existing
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

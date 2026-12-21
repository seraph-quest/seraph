"""Scheduled nightly judgment-rule drafting job (#1314).

Sweeps active, non-revoked, non-tombstone, non-expired operator sessions under
lifecycle tick fencing and invokes the deterministic clue sweep in
``src.memory.dreaming_promotion.draft_nightly_judgment_rules``.

Drafts are created strictly as ``PENDING_REVIEW`` for explicit operator review;
this job never performs model inference and never auto-adopts any rule.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

from sqlmodel import col, select

from src.audit.runtime import log_scheduler_job_event
from src.db.engine import get_session
from src.db.models import OperatorSession
from src.memory.dreaming_promotion import (
    JudgmentRuleStatus,
    draft_nightly_judgment_rules,
)
from src.runtime_plugins.lifecycle import (
    LifecycleBlocked,
    assert_tick_fence,
    current_tick,
    fenced_step,
)
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)

NIGHTLY_JUDGMENT_RULES_JOB_ID = "nightly_judgment_rule_drafting"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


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


async def _active_operator_sessions(now: datetime) -> list[tuple[str, str, str | None]]:
    """Return active ``(session_id, principal_id, operator_identity_id)`` tuples."""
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
    return [
        (record.id, record.principal_id, record.operator_identity_id)
        for record in records
        if _is_active_session(record, now)
    ]


async def run_nightly_judgment_rules() -> dict[str, int]:
    """Draft pending judgment rules across all active operator sessions.

    Runs deterministically with zero model inference; every emitted draft stays
    ``PENDING_REVIEW`` until an explicit operator transition acts on it.
    """
    logger.info("%s started", NIGHTLY_JUDGMENT_RULES_JOB_ID)
    started_at = get_clock().perf_counter()
    now = get_clock().now(timezone.utc)

    sessions_checked = 0
    drafts_count = 0
    failed_sessions = 0

    try:
        active_sessions = await _active_operator_sessions(now)
        if not active_sessions:
            await log_scheduler_job_event(
                job_name=NIGHTLY_JUDGMENT_RULES_JOB_ID,
                outcome="skipped",
                details={
                    "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                    "reason": "no_active_sessions",
                },
            )
            return {"sessions_checked": 0, "drafts_count": 0, "failed_sessions": 0}

        for session_id, principal_id, identity_id in active_sessions:
            try:
                if current_tick() is not None:
                    async with get_session() as fence_db:
                        await assert_tick_fence(fence_db)
                with fenced_step():
                    drafts: list[dict[str, Any]] = await draft_nightly_judgment_rules(
                        owner_session_id=session_id,
                        owner_principal_id=principal_id,
                        owner_identity_id=identity_id,
                    )
                for draft in drafts:
                    status = str(draft.get("status") or "")
                    if status != JudgmentRuleStatus.PENDING_REVIEW.value:
                        raise RuntimeError(
                            f"Unexpected non-pending judgment rule draft status: {status!r}"
                        )
                sessions_checked += 1
                drafts_count += len(drafts)
            except LifecycleBlocked as exc:
                await log_scheduler_job_event(
                    job_name=NIGHTLY_JUDGMENT_RULES_JOB_ID,
                    outcome="blocked",
                    details={
                        "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                        "reason": exc.reason_code,
                        "sessions_checked": sessions_checked,
                        "drafts_count": drafts_count,
                    },
                )
                raise
            except Exception:
                failed_sessions += 1
                logger.exception(
                    "%s failed for session_id=%s",
                    NIGHTLY_JUDGMENT_RULES_JOB_ID,
                    session_id,
                )

        outcome = "succeeded" if failed_sessions == 0 else "failed"
        await log_scheduler_job_event(
            job_name=NIGHTLY_JUDGMENT_RULES_JOB_ID,
            outcome=outcome,
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "sessions_checked": sessions_checked,
                "drafts_count": drafts_count,
                "failed_sessions": failed_sessions,
                "allow_model_inference": False,
            },
        )
        logger.info(
            "%s finished: sessions=%d drafts=%d failed=%d",
            NIGHTLY_JUDGMENT_RULES_JOB_ID,
            sessions_checked,
            drafts_count,
            failed_sessions,
        )
    except LifecycleBlocked:
        raise
    except Exception as exc:
        await log_scheduler_job_event(
            job_name=NIGHTLY_JUDGMENT_RULES_JOB_ID,
            outcome="failed",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "error": str(exc),
                "sessions_checked": sessions_checked,
                "drafts_count": drafts_count,
            },
        )
        logger.exception("%s failed", NIGHTLY_JUDGMENT_RULES_JOB_ID)
    return {
        "sessions_checked": sessions_checked,
        "drafts_count": drafts_count,
        "failed_sessions": failed_sessions,
    }

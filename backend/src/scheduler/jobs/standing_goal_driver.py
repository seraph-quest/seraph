"""Scheduled standing /goal contract driver job (#1108).

Evaluates active standing goal contracts for active, non-revoked, non-expired,
non-tombstone operator sessions on a bounded scheduler cadence using
``standing_goal_service.evaluate_due_contracts``.

Every evaluation respects ``max_iterations`` and ``max_wall_clock_seconds``,
runs under lifecycle tick fencing (``fenced_step()``), and performs zero model
inference.
"""

from __future__ import annotations

from datetime import timezone
import logging

from src.audit.runtime import log_scheduler_job_event
from src.goals.standing_contracts import standing_goal_service
from src.runtime_plugins.lifecycle import LifecycleBlocked
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)

STANDING_GOAL_DRIVER_JOB_ID = "standing_goal_driver"
STANDING_GOAL_DRIVER_INTERVAL_MINUTES = 5


async def run_standing_goal_driver() -> dict[str, int]:
    """Evaluate active standing goal contracts across all active operator sessions."""
    logger.info("%s started", STANDING_GOAL_DRIVER_JOB_ID)
    started_at = get_clock().perf_counter()
    now = get_clock().now(timezone.utc)

    counts = {
        "sessions_checked": 0,
        "contracts_checked": 0,
        "completed_count": 0,
        "exhausted_count": 0,
        "failed_contracts": 0,
    }

    try:
        await standing_goal_service.evaluate_due_contracts(now=now, counts=counts)
        duration_ms = int((get_clock().perf_counter() - started_at) * 1000)
        if counts["sessions_checked"] == 0:
            await log_scheduler_job_event(
                job_name=STANDING_GOAL_DRIVER_JOB_ID,
                outcome="skipped",
                details={
                    "duration_ms": duration_ms,
                    "reason": "no_active_sessions",
                    "allow_model_inference": False,
                },
            )
            return counts

        outcome = "succeeded" if counts["failed_contracts"] == 0 else "failed"
        await log_scheduler_job_event(
            job_name=STANDING_GOAL_DRIVER_JOB_ID,
            outcome=outcome,
            details={
                "duration_ms": duration_ms,
                **counts,
                "allow_model_inference": False,
            },
        )
        logger.info(
            "%s finished: sessions=%d contracts=%d completed=%d exhausted=%d failed=%d",
            STANDING_GOAL_DRIVER_JOB_ID,
            counts["sessions_checked"],
            counts["contracts_checked"],
            counts["completed_count"],
            counts["exhausted_count"],
            counts["failed_contracts"],
        )
    except LifecycleBlocked as exc:
        await log_scheduler_job_event(
            job_name=STANDING_GOAL_DRIVER_JOB_ID,
            outcome="blocked",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "reason": exc.reason_code,
                **counts,
                "allow_model_inference": False,
            },
        )
        raise
    except Exception as exc:
        await log_scheduler_job_event(
            job_name=STANDING_GOAL_DRIVER_JOB_ID,
            outcome="failed",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "error": str(exc),
                **counts,
                "allow_model_inference": False,
            },
        )
        logger.exception("%s failed", STANDING_GOAL_DRIVER_JOB_ID)
    return counts

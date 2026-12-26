"""Scheduled daily proactive research dossier job (#1752).

Evaluates all enabled research blueprint instances deterministically with zero
LLM inference (`allow_model_inference=False`, `synthesizer=None`), persists the
daily Markdown + JSON dossier under the canonical workspace `artifacts/` root,
and sends a concise idempotent Telegram summary keyed by `dossier_date` when
Telegram is paired (fail-safe when unpaired).
"""

from __future__ import annotations

from datetime import timezone
import logging
from pathlib import Path
from typing import Any

from config.settings import settings
from src.audit.runtime import log_scheduler_job_event
from src.db.engine import get_session
from src.runtime_plugins.lifecycle import (
    LifecycleBlocked,
    assert_tick_fence,
    current_tick,
    fenced_step,
)
from src.utils.clock import get_clock
from src.workflows.proactive_research import (
    ProactiveResearchError,
    run_enabled_research_blueprints_and_build_dossier_async,
    send_dossier_telegram_summary,
)

logger = logging.getLogger(__name__)

RESEARCH_DOSSIER_DAILY_JOB_ID = "research_dossier_daily"


async def run_research_dossier_daily(
    *,
    workspace_dir: str | Path | None = None,
    dossier_date: str | None = None,
    telegram_adapter: Any | None = None,
) -> dict[str, Any]:
    """Build today's deterministic proactive research dossier and notify Telegram idempotently."""
    logger.info("%s started", RESEARCH_DOSSIER_DAILY_JOB_ID)
    started_at = get_clock().perf_counter()
    now = get_clock().now(timezone.utc)
    effective_date = (dossier_date or now.strftime("%Y-%m-%d")).strip()
    effective_workspace = Path(workspace_dir or settings.workspace_dir)

    try:
        if current_tick() is not None:
            async with get_session() as fence_db:
                await assert_tick_fence(fence_db)

        with fenced_step():
            run_result = await run_enabled_research_blueprints_and_build_dossier_async(
                workspace_dir=effective_workspace,
                dossier_date=effective_date,
                include_inbox_captures=True,
            )

        if current_tick() is not None:
            async with get_session() as fence_db:
                await assert_tick_fence(fence_db)

        telegram_receipt = await send_dossier_telegram_summary(
            run_result.dossier,
            workspace_dir=effective_workspace,
            telegram_adapter=telegram_adapter,
            expected_owner_principal_id=None,
        )

        duration_ms = int((get_clock().perf_counter() - started_at) * 1000)
        summary: dict[str, Any] = {
            "dossier_id": run_result.dossier.dossier_id,
            "dossier_date": run_result.dossier.dossier_date,
            "evaluated_instance_count": run_result.evaluated_instance_count,
            "skipped_instance_count": run_result.skipped_instance_count,
            "failed_instance_count": len(run_result.failed_instances),
            "changed_signal_count": run_result.dossier.changed_signal_count,
            "action_card_count": len(run_result.dossier.action_cards),
            "telegram_status": telegram_receipt.status.value,
            "telegram_reason": telegram_receipt.reason,
            "allow_model_inference": False,
            "duration_ms": duration_ms,
        }
        await log_scheduler_job_event(
            job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
            outcome="succeeded",
            details=summary,
        )
        logger.info(
            "%s finished: dossier_id=%s date=%s evaluated=%d changed=%d telegram=%s",
            RESEARCH_DOSSIER_DAILY_JOB_ID,
            run_result.dossier.dossier_id,
            run_result.dossier.dossier_date,
            run_result.evaluated_instance_count,
            run_result.dossier.changed_signal_count,
            telegram_receipt.status.value,
        )
        return summary
    except LifecycleBlocked as exc:
        await log_scheduler_job_event(
            job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
            outcome="blocked",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "reason": exc.reason_code,
                "dossier_date": effective_date,
                "allow_model_inference": False,
            },
        )
        raise
    except Exception as exc:
        error_code = exc.code if isinstance(exc, ProactiveResearchError) else None
        await log_scheduler_job_event(
            job_name=RESEARCH_DOSSIER_DAILY_JOB_ID,
            outcome="failed",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "error_type": type(exc).__name__,
                **({"error_code": error_code} if error_code is not None else {}),
                "dossier_date": effective_date,
                "allow_model_inference": False,
            },
        )
        logger.exception("%s failed", RESEARCH_DOSSIER_DAILY_JOB_ID)
        return {
            "dossier_id": None,
            "dossier_date": effective_date,
            "evaluated_instance_count": 0,
            "skipped_instance_count": 0,
            "failed_instance_count": 0,
            "changed_signal_count": 0,
            "action_card_count": 0,
            "telegram_status": "failed",
            "telegram_reason": type(exc).__name__,
            "allow_model_inference": False,
        }


__all__ = [
    "RESEARCH_DOSSIER_DAILY_JOB_ID",
    "run_research_dossier_daily",
]

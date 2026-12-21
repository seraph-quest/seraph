"""Scheduled Seraph analysis for already-ingested screenshot-folder images."""

from __future__ import annotations

import asyncio
import logging
import math
from time import perf_counter

from config.settings import settings
from src.audit.runtime import log_scheduler_job_event
from src.observer.screenshot_folder_source import (
    ScreenshotFolderAnalysisResult,
    analyze_pending_screenshot_folder_observations,
)
from src.observer.screenshot_semantic_analysis import (screenshot_semantic_analysis_background_slots,
                                                           screenshot_semantic_analysis_enabled)
from src.utils.background import track_task
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)
_ANALYSIS_LOCK = asyncio.Lock()
_MAX_SCHEDULED_ANALYSIS_LIMIT = 100
_MAX_SCHEDULED_ANALYSIS_CONCURRENCY = 2
_EMPTY_BACKLOG_AUDIT_INTERVAL_SECONDS = 3600.0
_LAST_AUDITED_AT_KEY = "last_audited_at"
_EMPTY_BACKLOG_AUDIT_STATE: dict[str, float] = {}


def reset_empty_backlog_audit_throttle() -> None:
    """Clear the in-process empty-backlog skip audit throttle."""
    _EMPTY_BACKLOG_AUDIT_STATE.clear()


def _should_audit_empty_backlog() -> bool:
    now = get_clock().monotonic()
    last = _EMPTY_BACKLOG_AUDIT_STATE.get(_LAST_AUDITED_AT_KEY)
    if last is not None and 0.0 <= (now - last) < _EMPTY_BACKLOG_AUDIT_INTERVAL_SECONDS:
        return False
    _EMPTY_BACKLOG_AUDIT_STATE[_LAST_AUDITED_AT_KEY] = now
    return True


def _clamped_limit() -> int:
    try:
        limit = int(settings.screenshot_folder_analysis_limit)
    except (TypeError, ValueError):
        limit = _MAX_SCHEDULED_ANALYSIS_LIMIT
    return max(1, min(limit, _MAX_SCHEDULED_ANALYSIS_LIMIT))


def _clamped_concurrency() -> int:
    try:
        concurrency = int(settings.screenshot_folder_analysis_concurrency)
    except (TypeError, ValueError):
        concurrency = _MAX_SCHEDULED_ANALYSIS_CONCURRENCY
    return max(1, min(concurrency, _MAX_SCHEDULED_ANALYSIS_CONCURRENCY))


def _analysis_job_timeout_seconds(*, limit: int, concurrency: int) -> float:
    try:
        base_timeout_seconds = float(settings.screenshot_folder_analysis_job_timeout_seconds)
    except (TypeError, ValueError):
        base_timeout_seconds = 30.0
    base_timeout_seconds = max(base_timeout_seconds, 1.0)
    batches = max(1, math.ceil(max(limit, 1) / max(concurrency, 1)))
    return base_timeout_seconds * batches


def _scheduled_batch_limit(*, limit: int, concurrency: int, available_slots: int) -> int:
    return max(0, min(limit, concurrency, max(available_slots, 0)))


def _log_late_analysis_task_failure(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    try:
        task.result()
    except Exception:
        logger.exception("screenshot_folder_analysis timed-out task failed during cancellation cleanup")


async def run_screenshot_folder_analysis() -> None:
    """Analyze pending local screenshot-folder observations."""
    started_at = perf_counter()
    logger.info("screenshot_folder_analysis: starting")
    if _ANALYSIS_LOCK.locked():
        logger.info("screenshot_folder_analysis: skipped; previous analysis still running")
        return
    from src.runtime_plugins.profiles import screenshot_folder_ingest_enabled
    if not screenshot_folder_ingest_enabled():
        reset_empty_backlog_audit_throttle()
        logger.info("screenshot_folder_analysis: skipped; screenshot folder ingest disabled")
        await log_scheduler_job_event(
            job_name="screenshot_folder_analysis",
            outcome="skipped",
            details={
                "duration_ms": int((perf_counter() - started_at) * 1000),
                "reason": "disabled",
            },
        )
        return
    # #1209: only while the observer plugin runs the screenshot-folder adapter; a refusal
    # is recorded once in the job status with its fix, never logged per tick.
    from src.runtime_plugins.adapters import adapter_gate
    if await adapter_gate.refuse_job("screenshot_folder_analysis", "screenshot_folder") is not None:
        return
    timeout_seconds = 0.0
    try:
        async with _ANALYSIS_LOCK:
            limit = _clamped_limit()
            concurrency = _clamped_concurrency()
            remaining = limit
            result = ScreenshotFolderAnalysisResult(scanned=0, analyzed=0, failed=0, skipped=0)
            feeder_iterations = 0
            last_batch_limit = 0
            stopped_reason = "limit_reached"
            while remaining > 0:
                available_slots = await screenshot_semantic_analysis_background_slots()
                if available_slots <= 0:
                    stopped_reason = "remote_inference_no_background_capacity"
                    break
                batch_limit = _scheduled_batch_limit(
                    limit=remaining,
                    concurrency=concurrency,
                    available_slots=available_slots,
                )
                batch_concurrency = min(concurrency, batch_limit)
                timeout_seconds = _analysis_job_timeout_seconds(limit=batch_limit, concurrency=batch_concurrency)
                logger.info(
                    (
                        "screenshot_folder_analysis: running limit=%d remaining=%d batch_limit=%d "
                        "concurrency=%d available_slots=%d timeout_seconds=%s"
                    ),
                    limit,
                    remaining,
                    batch_limit,
                    batch_concurrency,
                    available_slots,
                    timeout_seconds,
                )
                analysis_task = track_task(
                    analyze_pending_screenshot_folder_observations(
                        limit=batch_limit,
                        concurrency=batch_concurrency,
                    ),
                    name="screenshot_folder_analysis",
                )
                done, pending = await asyncio.wait({analysis_task}, timeout=timeout_seconds)
                if pending:
                    analysis_task.cancel()
                    analysis_task.add_done_callback(_log_late_analysis_task_failure)
                    raise asyncio.TimeoutError
                batch_result = next(iter(done)).result()
                feeder_iterations += 1
                last_batch_limit = batch_limit
                result = ScreenshotFolderAnalysisResult(
                    scanned=result.scanned + batch_result.scanned,
                    analyzed=result.analyzed + batch_result.analyzed,
                    failed=result.failed + batch_result.failed,
                    skipped=result.skipped + batch_result.skipped,
                    source_missing=result.source_missing + batch_result.source_missing,
                )
                remaining -= batch_limit
                if batch_result.scanned == 0:
                    stopped_reason = "backlog_empty"
                    break
    except asyncio.TimeoutError:
        reset_empty_backlog_audit_throttle()
        await adapter_gate.record_run(
            "screenshot_folder_analysis", "screenshot_analysis_timed_out",
            "The last screenshot analysis did not finish in time. Check the vision model in Settings; the next "
            "screenshot that is analysed clears this.")
        await log_scheduler_job_event(
            job_name="screenshot_folder_analysis",
            outcome="failed",
            details={
                "duration_ms": int((perf_counter() - started_at) * 1000),
                "error": "analysis job timed out",
                "timeout_seconds": timeout_seconds,
                "concurrency": _clamped_concurrency(),
            },
        )
        logger.warning(
            "screenshot_folder_analysis timed out after %ss",
            timeout_seconds,
        )
        return
    except Exception as exc:
        reset_empty_backlog_audit_throttle()
        await adapter_gate.record_run(
            "screenshot_folder_analysis", "screenshot_analysis_error",
            "The last screenshot analysis stopped on an internal error. See the backend log, and restart Seraph if it "
            "repeats; the next run that completes clears this.")
        await log_scheduler_job_event(
            job_name="screenshot_folder_analysis",
            outcome="failed",
            details={
                "duration_ms": int((perf_counter() - started_at) * 1000),
                "error": str(exc),
            },
        )
        logger.exception("screenshot_folder_analysis failed")
        return

    # Model and route errors are counted per image, not raised. With nothing attempted an earlier failure stands.
    if result.analyzed or not screenshot_semantic_analysis_enabled():
        await adapter_gate.record_run("screenshot_folder_analysis")
    elif result.failed > result.source_missing:
        await adapter_gate.record_run(
            "screenshot_folder_analysis", "screenshot_analysis_failed",
            "No screenshot in the last run could be analysed. Check the vision model in Settings, and see the backend "
            "log for the reason per image; the next screenshot that is analysed clears this.")
    elif feeder_iterations:
        # A completed run disproves an internal error, but says nothing about the model.
        await adapter_gate.record_run("screenshot_folder_analysis", clears="screenshot_analysis_error")
    outcome = "succeeded"
    if result.failed:
        outcome = "degraded"
    elif result.analyzed == 0:
        outcome = "skipped"
    duration_ms = int((perf_counter() - started_at) * 1000)
    if outcome == "skipped" and result.scanned == 0 and stopped_reason == "backlog_empty":
        # Polled every second: audit only on transition into empty backlog and at most hourly thereafter.
        should_audit = _should_audit_empty_backlog()
    else:
        should_audit = True
        if result.scanned > 0:
            reset_empty_backlog_audit_throttle()
    if should_audit:
        logger.info(
            "screenshot_folder_analysis: completed outcome=%s scanned=%d analyzed=%d failed=%d skipped=%d duration_ms=%d",
            outcome,
            result.scanned,
            result.analyzed,
            result.failed,
            result.skipped,
            duration_ms,
        )
        await log_scheduler_job_event(
            job_name="screenshot_folder_analysis",
            outcome=outcome,
            details={
                "duration_ms": duration_ms,
                "scanned": result.scanned,
                "analyzed": result.analyzed,
                "failed": result.failed,
                "skipped": result.skipped,
                "concurrency": _clamped_concurrency(),
                "batch_limit": last_batch_limit,
                "feeder_iterations": feeder_iterations,
                "stopped_reason": stopped_reason,
            },
        )
        logger.info(
            "screenshot_folder_analysis: scanned=%d analyzed=%d failed=%d skipped=%d",
            result.scanned,
            result.analyzed,
            result.failed,
            result.skipped,
        )
    else:
        logger.debug(
            "screenshot_folder_analysis: empty backlog skip suppressed duration_ms=%d",
            duration_ms,
        )

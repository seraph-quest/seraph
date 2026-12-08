"""Scheduled Seraph ingestion for local screenshot image folders."""

from __future__ import annotations

import asyncio
import logging
import os
from time import perf_counter

from config.settings import settings
from src.audit.runtime import log_scheduler_job_event
from src.observer.screenshot_folder_source import resolve_screenshot_folder, scan_screenshot_folder

logger = logging.getLogger(__name__)
_INGEST_LOCK = asyncio.Lock()
_MAX_SCHEDULED_SCAN_LIMIT = 1000


def _clamped_limit() -> int:
    try:
        limit = int(settings.screenshot_folder_ingest_limit)
    except (TypeError, ValueError):
        limit = 100
    return max(1, min(limit, _MAX_SCHEDULED_SCAN_LIMIT))


async def run_screenshot_folder_ingest() -> None:
    """Scan the configured screenshot folder for new image files."""
    started_at = perf_counter()
    root = resolve_screenshot_folder()
    if _INGEST_LOCK.locked():
        await log_scheduler_job_event(
            job_name="screenshot_folder_ingest",
            outcome="skipped",
            details={
                "duration_ms": int((perf_counter() - started_at) * 1000),
                "reason": "scan_already_running",
                "screenshot_folder": str(root),
            },
        )
        return
    from src.runtime_plugins.profiles import screenshot_folder_ingest_enabled
    if not screenshot_folder_ingest_enabled(settings.screenshot_folder_ingest_enabled):
        await log_scheduler_job_event(
            job_name="screenshot_folder_ingest",
            outcome="skipped",
            details={
                "duration_ms": int((perf_counter() - started_at) * 1000),
                "reason": "disabled",
                "screenshot_folder": str(root),
            },
        )
        return
    # #1209: the observer plugin runs this adapter only while seraph.observer.v1 is active
    # and its consent is current; otherwise the tick is refused and the block is recorded
    # once in the job status with its fix (degraded, never fenced; no per-tick log).
    from src.runtime_plugins.adapters import adapter_gate
    if await adapter_gate.refuse_job("screenshot_folder_ingest", "screenshot_folder") is not None:
        return

    try:
        if not root.is_dir():
            # Ingest is on by default, so a folder nobody set up is inactive, not a fault.
            await adapter_gate.record_run(
                "screenshot_folder_ingest", "screenshot_folder_missing",
                "The screenshot folder does not exist. Create it or pick another one in Settings, or turn "
                "ingest off: add the row {\"id\": \"seraph.scheduler.v1#screenshot_folder_ingest\", \"value\": false} "
                "to <workspace>/composition.patch.json and restart. A new file needs the whole document: "
                "{\"schema\": \"seraph-composition-patch.v1\", \"rows\": [<the row>]}.", fault=False)
            await log_scheduler_job_event(
                job_name="screenshot_folder_ingest",
                outcome="skipped",
                details={
                    "duration_ms": int((perf_counter() - started_at) * 1000),
                    "reason": "screenshot_folder_missing",
                    "screenshot_folder": str(root),
                },
            )
            return
        # The recursive listing below reads an unreadable folder as empty; this call raises.
        with os.scandir(root):
            pass
        async with _INGEST_LOCK:
            result = await scan_screenshot_folder(root, limit=_clamped_limit())
    except Exception as exc:
        await adapter_gate.record_run(
            "screenshot_folder_ingest", "screenshot_folder_scan_failed",
            "The last scan of the screenshot folder failed. Check in Settings that the folder is readable or pick another "
            "one; the next scan that works clears this.")
        await log_scheduler_job_event(
            job_name="screenshot_folder_ingest",
            outcome="failed",
            details={
                "duration_ms": int((perf_counter() - started_at) * 1000),
                "screenshot_folder": str(root),
                "error": str(exc),
            },
        )
        logger.exception("screenshot_folder_ingest failed")
        return

    if result.rejected and not result.ingested and not result.skipped_duplicates:
        logger.warning("screenshot_folder_ingest: no image could be ingested; first reason: %s",
                       result.rejected[0].get("reason"))
        await adapter_gate.record_run(
            "screenshot_folder_ingest", "screenshot_folder_images_rejected",
            "Seraph could not open or store any image in the screenshot folder. Check that the files are readable, and "
            "see the backend log if they are; the next scan that works clears this.")
    else:
        await adapter_gate.record_run("screenshot_folder_ingest")
    outcome = "succeeded"
    if result.rejected:
        outcome = "degraded"
    elif result.ingested == 0:
        outcome = "skipped"
    await log_scheduler_job_event(
        job_name="screenshot_folder_ingest",
        outcome=outcome,
        details={
            "duration_ms": int((perf_counter() - started_at) * 1000),
            "screenshot_folder": str(root),
            "scanned": result.scanned,
            "ingested": result.ingested,
            "skipped_duplicates": result.skipped_duplicates,
            "rejected_count": len(result.rejected),
        },
    )
    logger.info(
        "screenshot_folder_ingest: scanned=%d ingested=%d duplicates=%d rejected=%d",
        result.scanned,
        result.ingested,
        result.skipped_duplicates,
        len(result.rejected),
    )

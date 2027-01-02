import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from config.settings import settings
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal

logger = logging.getLogger(__name__)

_scheduler: AsyncIOScheduler | None = None
_scheduler_loop: asyncio.AbstractEventLoop | None = None


def _async_job_wrapper(
    coro_func,
    _loop: asyncio.AbstractEventLoop,
    *,
    job_id: str,
    allow_model_inference: bool = False,
):
    """Wrap an async job function so APScheduler 3.x can run it.

    Keep the returned callable async so AsyncIOScheduler tracks the real
    coroutine lifetime without blocking the app loop.
    """
    async def _run_with_authority():
        if allow_model_inference and await _skip_disabled_inference_job(job_id):
            return
        execution_job_id = f"scheduler:{job_id}:{uuid4().hex}"
        principal = TrustPrincipal(
            principal_id=f"service:scheduler:{job_id}",
            principal_type=PrincipalType.SERVICE,
            grants=((AuthorityGrant.MODEL_INFERENCE,) if allow_model_inference else ()),
            job_id=execution_job_id,
        )
        tokens = set_runtime_context(None, "high_risk", trust_principal=principal)
        try:
            await coro_func()
        finally:
            reset_runtime_context(tokens)

    async def wrapper():
        try:
            if asyncio.get_running_loop() is _loop:
                await _run_with_authority()
            else:
                future = asyncio.run_coroutine_threadsafe(_run_with_authority(), _loop)
                await asyncio.wrap_future(future)
        except Exception:
            logger.exception("Scheduled job %s failed", getattr(coro_func, "__name__", repr(coro_func)))
            raise
    return wrapper


def _lifecycle_job(func, *, job_id: str):
    """Gate one registered job by its lifecycle domain (#1025); retention jobs are exempt.

    The timer keeps its phase: a tick whose domain is not active returns at
    entry with a visible block instead of the instance being paused.
    """
    async def gated():
        from src.runtime_plugins.lifecycle import runtime_lifecycle
        return await runtime_lifecycle.run_gated(job_id, func)

    gated.__name__ = f"lifecycle_{job_id}"
    gated.__qualname__ = gated.__name__
    return gated


def _record_missed_fire(event) -> None:
    """A fire dropped past its misfire grace stays visible (``skipped / missed_fire``)."""
    # The listener runs on the scheduler's event loop; the durable status write is one tracked task.
    try:
        import asyncio
        from src.scheduler.background_inference import record_scheduler_job_missed
        from src.utils.background import track_task
        asyncio.get_running_loop()
        track_task(record_scheduler_job_missed(str(event.job_id)), name="scheduler_missed_fire_status")
    except Exception:
        logger.warning("Could not record a missed fire of %s", getattr(event, "job_id", "?"), exc_info=True)


async def _skip_disabled_inference_job(job_id: str) -> bool:
    """Skip a whole governed job the operator switched off; no model call runs."""
    from src.scheduler.background_inference import (
        DISABLED_BY_OPERATOR,
        SETTINGS_UNREADABLE,
        background_inference_job_enabled,
        is_whole_job_toggle,
        read_background_inference_settings,
        record_background_inference_run,
        record_background_inference_skip,
    )

    if not is_whole_job_toggle(job_id):
        return False
    if background_inference_job_enabled(job_id):
        await record_background_inference_run(job_id)
        return False
    _enabled, error = read_background_inference_settings()
    reason = SETTINGS_UNREADABLE if error else DISABLED_BY_OPERATOR
    # Audited once per transition, then hourly (#1112): screenshot folder
    # analysis polls every second.
    if await record_background_inference_skip(job_id, reason):
        from src.audit.runtime import log_scheduler_job_event

        await log_scheduler_job_event(job_name=job_id, outcome="skipped", details={"reason": reason})
        logger.info("Scheduled job %s skipped: %s", job_id, reason)
    return True


def _validate_timezone(tz_name: str) -> str:
    """Validate timezone string, falling back to UTC with a warning."""
    try:
        import zoneinfo
        zoneinfo.ZoneInfo(tz_name)
        return tz_name
    except (KeyError, Exception):
        logger.warning(
            "Invalid USER_TIMEZONE %r — falling back to UTC. "
            "See: python -c 'import zoneinfo; print(sorted(zoneinfo.available_timezones()))'",
            tz_name,
        )
        return "UTC"


def _settings_int(name: str, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    raw = getattr(settings, name, default)
    if not isinstance(raw, (int, str)) or isinstance(raw, bool):
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if minimum is not None and value < minimum:
        return default
    if maximum is not None and value > maximum:
        return default
    return value


def _startup_next_run(enabled: bool, *, delay_seconds: int = 0) -> datetime | None:
    """Return an immediate first run for enabled jobs that should catch up local state."""
    return datetime.now(timezone.utc) + timedelta(seconds=max(delay_seconds, 0)) if enabled else None


def init_scheduler(*, retention_only: bool = False) -> AsyncIOScheduler | None:
    """Create and start the background scheduler with all configured jobs.

    ``retention_only`` (a management-only boot, #1210) registers only the
    retention jobs, which delete data past its retention whatever runs.
    Returns None if scheduler is disabled via settings.
    """
    global _scheduler, _scheduler_loop

    from src.runtime_plugins.profiles import (scheduler_enabled, screenshot_folder_ingest_enabled,
                                              screenshot_observation_digest_enabled)
    if not scheduler_enabled():
        logger.info("Scheduler disabled (seraph.scheduler.v1#enabled patch row)")
        return None

    _scheduler = AsyncIOScheduler()
    validated_tz = _validate_timezone(settings.user_timezone)

    loop = asyncio.get_running_loop()
    _scheduler_loop = loop

    from src.scheduler.jobs.memory_consolidation import run_memory_consolidation
    from src.scheduler.jobs.goal_check import run_goal_check
    from src.scheduler.jobs.calendar_scan import run_calendar_scan
    from src.scheduler.jobs.strategist_tick import run_strategist_tick
    from src.work_board.dispatcher import run_work_board_dispatch
    from src.guardian.opportunity_runtime import run_opportunity_tick
    from src.guardian.goal_discovery import run_goal_discovery_tick
    from src.guardian.programme_digest import tick as run_programme_digest_tick
    from src.scheduler.jobs.daily_briefing import run_daily_briefing
    from src.scheduler.jobs.evening_review import run_evening_review
    from src.scheduler.jobs.activity_digest import run_activity_digest
    from src.scheduler.jobs.end_of_day_goal_report import run_end_of_day_goal_report
    from src.scheduler.jobs.screenshot_folder_ingest import run_screenshot_folder_ingest
    from src.scheduler.jobs.screenshot_folder_analysis import run_screenshot_folder_analysis
    from src.scheduler.jobs.screenshot_observation_digest import run_screenshot_observation_digest
    from src.scheduler.jobs.weekly_activity_review import run_weekly_activity_review
    from src.scheduler.jobs.screen_cleanup import run_screen_cleanup
    from src.runtime_plugins.bound_adapters import run_cordis_mail_retention
    from src.scheduler.jobs.inference_ledger_verification import run_inference_ledger_verification
    from src.scheduler.jobs.nightly_judgment_rules import run_nightly_judgment_rules
    from src.scheduler.jobs.connector_triage import (
        CONNECTOR_TRIAGE_INTERVAL_MINUTES,
        run_connector_triage,
    )
    from src.scheduler.jobs.standing_goal_driver import (
        STANDING_GOAL_DRIVER_INTERVAL_MINUTES,
        run_standing_goal_driver,
    )
    from src.scheduler.jobs.research_dossier_daily import run_research_dossier_daily
    from src.memory.entity_wiki_rollups import (
        ENTITY_WIKI_DAILY_ROLLUP_JOB_ID,
        ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID,
        run_entity_wiki_daily_rollup,
        run_entity_wiki_weekly_rollup,
    )
    from src.memory.entity_wiki_extraction import run_entity_wiki_daily_extract_proposals

    jobs = [
        {
            "func": _async_job_wrapper(run_programme_digest_tick, loop, job_id="programme_daily_digest"),
            "trigger": IntervalTrigger(seconds=60),
            "id": "programme_daily_digest",
            "name": "Daily programme Inbox digest (08:00 local)",
            "next_run_time": _startup_next_run(True, delay_seconds=10),
            "misfire_grace_time": 60,
        },
        {
            "func": _async_job_wrapper(run_goal_discovery_tick, loop, job_id="goal_public_discovery"),
            "trigger": IntervalTrigger(seconds=60),
            "id": "goal_public_discovery",
            "name": "Finite public Goal discovery",
            "next_run_time": _startup_next_run(True, delay_seconds=5),
            "misfire_grace_time": 60,
        },
        {
            "func": _async_job_wrapper(run_memory_consolidation, loop, job_id="memory_consolidation", allow_model_inference=True),
            "trigger": IntervalTrigger(minutes=settings.memory_consolidation_interval_min),
            "id": "memory_consolidation",
            "name": "Memory consolidation",
        },
        {
            "func": _async_job_wrapper(run_goal_check, loop, job_id="goal_check"),
            "trigger": IntervalTrigger(hours=settings.goal_check_interval_hours),
            "id": "goal_check",
            "name": "Goal check",
        },
        {
            "func": _async_job_wrapper(run_calendar_scan, loop, job_id="calendar_scan"),
            "trigger": IntervalTrigger(minutes=settings.calendar_scan_interval_min),
            "id": "calendar_scan",
            "name": "Calendar scan",
        },
        {
            "func": _async_job_wrapper(run_strategist_tick, loop, job_id="strategist_tick", allow_model_inference=True),
            "trigger": IntervalTrigger(minutes=settings.strategist_interval_min),
            "id": "strategist_tick",
            "name": "Strategist tick",
        },
        {
            "func": _async_job_wrapper(run_work_board_dispatch, loop, job_id="work_board_dispatch"),
            "trigger": IntervalTrigger(seconds=5),
            "id": "work_board_dispatch",
            "name": "Operator work-board dispatch",
            "misfire_grace_time": 5,
        },
        {
            "func": _async_job_wrapper(run_opportunity_tick, loop, job_id="guardian_opportunity_assessment", allow_model_inference=True),
            "trigger": IntervalTrigger(seconds=5),
            "id": "guardian_opportunity_assessment",
            "name": "Bounded guardian opportunity assessment",
            "misfire_grace_time": 5,
        },
        {
            "func": _async_job_wrapper(run_daily_briefing, loop, job_id="daily_briefing", allow_model_inference=True),
            "trigger": CronTrigger(
                hour=settings.morning_briefing_hour,
                timezone=validated_tz,
            ),
            "id": "daily_briefing",
            "name": "Daily briefing",
        },
        {
            "func": _async_job_wrapper(run_evening_review, loop, job_id="evening_review", allow_model_inference=True),
            "trigger": CronTrigger(
                hour=settings.evening_review_hour,
                timezone=validated_tz,
            ),
            "id": "evening_review",
            "name": "Evening review",
        },
        {
            "func": _async_job_wrapper(run_activity_digest, loop, job_id="activity_digest", allow_model_inference=True),
            "trigger": CronTrigger(
                hour=settings.activity_digest_hour,
                timezone=validated_tz,
            ),
            "id": "activity_digest",
            "name": "Activity digest",
        },
        {
            "func": _async_job_wrapper(run_end_of_day_goal_report, loop, job_id="end_of_day_goal_report", allow_model_inference=True),
            "trigger": CronTrigger(
                hour=_settings_int("end_of_day_report_hour", 21, minimum=0, maximum=23),
                timezone=validated_tz,
            ),
            "id": "end_of_day_goal_report",
            "name": "End-of-day goal report",
        },
        {
            "func": _async_job_wrapper(run_weekly_activity_review, loop, job_id="weekly_activity_review", allow_model_inference=True),
            "trigger": CronTrigger(
                day_of_week="sun",
                hour=settings.weekly_review_hour,
                timezone=validated_tz,
            ),
            "id": "weekly_activity_review",
            "name": "Weekly activity review",
        },
        {
            "func": _async_job_wrapper(run_screenshot_folder_ingest, loop, job_id="screenshot_folder_ingest"),
            "trigger": IntervalTrigger(
                minutes=_settings_int("screenshot_folder_ingest_interval_min", 5, minimum=1, maximum=1440)
            ),
            "id": "screenshot_folder_ingest",
            "name": "Screenshot folder image ingest",
            "next_run_time": _startup_next_run(
                screenshot_folder_ingest_enabled()),
            "misfire_grace_time": 120,
        },
        {
            "func": _async_job_wrapper(run_screenshot_folder_analysis, loop, job_id="screenshot_folder_analysis", allow_model_inference=True),
            "trigger": IntervalTrigger(
                seconds=_settings_int("screenshot_folder_analysis_interval_seconds", 1, minimum=1, maximum=300)
            ),
            "id": "screenshot_folder_analysis",
            "name": "Screenshot folder semantic analysis",
            "next_run_time": _startup_next_run(
                screenshot_folder_ingest_enabled(), delay_seconds=10),
            "misfire_grace_time": 120,
        },
        {
            "func": _async_job_wrapper(run_screenshot_observation_digest, loop, job_id="screenshot_observation_digest", allow_model_inference=True),
            "trigger": IntervalTrigger(
                minutes=_settings_int("screenshot_observation_digest_interval_min", 15, minimum=1, maximum=1440)
            ),
            "id": "screenshot_observation_digest",
            "name": "Screenshot observation digest",
            "next_run_time": _startup_next_run(
                screenshot_observation_digest_enabled()),
            "misfire_grace_time": 120,
        },
        {
            "func": _async_job_wrapper(run_screen_cleanup, loop, job_id="screen_cleanup"),
            "trigger": CronTrigger(hour=3, timezone=validated_tz),
            "id": "screen_cleanup",
            "name": "Screen observation cleanup",
        },
        {
            # #1092: an idle server still deletes Cordis mail results past their retention.
            "func": _async_job_wrapper(run_cordis_mail_retention, loop, job_id="cordis_mail_retention"),
            "trigger": IntervalTrigger(minutes=15),
            "id": "cordis_mail_retention",
            "name": "Cordis mail result retention",
            "next_run_time": _startup_next_run(True, delay_seconds=120),
            "misfire_grace_time": 900,
        },
        {
            # Finds an edit to an untouched ledger row while nothing is
            # written; ledger writes start the same off-lock pass themselves.
            "func": _async_job_wrapper(run_inference_ledger_verification, loop, job_id="inference_ledger_verification"),
            "trigger": IntervalTrigger(minutes=10),
            "id": "inference_ledger_verification",
            "name": "Inference cost ledger full verification",
            "next_run_time": _startup_next_run(True, delay_seconds=120),
            "misfire_grace_time": 300,
        },
        {
            # #1314: deterministic nightly clue sweep; creates PENDING_REVIEW drafts only.
            "func": _async_job_wrapper(
                run_nightly_judgment_rules,
                loop,
                job_id="nightly_judgment_rule_drafting",
                allow_model_inference=False,
            ),
            "trigger": CronTrigger(hour=2, minute=30, timezone=validated_tz),
            "id": "nightly_judgment_rule_drafting",
            "name": "Nightly judgment-rule drafting",
        },
        {
            # #1683: quiet-hours triage ingest over Slack/M365/Gmail evidence (no outbound writes).
            "func": _async_job_wrapper(
                run_connector_triage,
                loop,
                job_id="connector_triage_ingest",
                allow_model_inference=False,
            ),
            "trigger": IntervalTrigger(minutes=CONNECTOR_TRIAGE_INTERVAL_MINUTES),
            "id": "connector_triage_ingest",
            "name": "Quiet-hours connector triage ingest",
            "misfire_grace_time": 120,
        },
        {
            # #1108: bounded deterministic evaluator for active standing /goal contracts (no inference).
            "func": _async_job_wrapper(
                run_standing_goal_driver,
                loop,
                job_id="standing_goal_driver",
                allow_model_inference=False,
            ),
            "trigger": IntervalTrigger(minutes=STANDING_GOAL_DRIVER_INTERVAL_MINUTES),
            "id": "standing_goal_driver",
            "name": "Standing goal contract driver",
            "misfire_grace_time": 120,
        },
        {
            # #1752: deterministic daily proactive research dossier build (zero inference).
            "func": _async_job_wrapper(
                run_research_dossier_daily,
                loop,
                job_id="research_dossier_daily",
                allow_model_inference=False,
            ),
            "trigger": CronTrigger(
                hour=_settings_int("research_dossier_daily_hour", 8, minimum=0, maximum=23),
                minute=15,
                timezone=validated_tz,
            ),
            "id": "research_dossier_daily",
            "name": "Daily proactive research dossier",
            "misfire_grace_time": 300,
        },
        {
            # #1313: deterministic daily Entity Wiki summary rollup archive (zero inference).
            "func": _async_job_wrapper(
                run_entity_wiki_daily_rollup,
                loop,
                job_id=ENTITY_WIKI_DAILY_ROLLUP_JOB_ID,
                allow_model_inference=False,
            ),
            "trigger": CronTrigger(hour=3, minute=30, timezone=validated_tz),
            "id": "entity_wiki_daily_rollup",
            "name": "Daily Entity Wiki summary rollup",
            "misfire_grace_time": 300,
        },
        {
            # #1313: consented, deterministic daily proposal-only entity-wiki extraction (zero inference).
            "func": _async_job_wrapper(
                run_entity_wiki_daily_extract_proposals,
                loop,
                job_id="entity_wiki_daily_extract_proposals",
                allow_model_inference=False,
            ),
            "trigger": CronTrigger(hour=3, minute=45, timezone=validated_tz),
            "id": "entity_wiki_daily_extract_proposals",
            "name": "Daily consented Entity Wiki proposal extraction",
            "misfire_grace_time": 300,
        },
        {
            # #1313: deterministic weekly Entity Wiki summary rollup archive (zero inference).
            "func": _async_job_wrapper(
                run_entity_wiki_weekly_rollup,
                loop,
                job_id=ENTITY_WIKI_WEEKLY_ROLLUP_JOB_ID,
                allow_model_inference=False,
            ),
            "trigger": CronTrigger(day_of_week="sun", hour=4, minute=0, timezone=validated_tz),
            "id": "entity_wiki_weekly_rollup",
            "name": "Weekly Entity Wiki summary rollup",
            "misfire_grace_time": 300,
        },
    ]

    from src.runtime_plugins.lifecycle import RETENTION_JOBS, job_domain

    if retention_only:
        jobs = [job for job in jobs if job["id"] in RETENTION_JOBS]
    for job in jobs:
        try:
            job_domain(job["id"])  # an unclassified system job is refused, never ungated
            _scheduler.add_job(**{**job, "func": _lifecycle_job(job["func"], job_id=job["id"])},
                               replace_existing=True, coalesce=True, max_instances=1)
        except Exception:
            logger.exception("Failed to register job: %s", job["id"])

    from apscheduler.events import EVENT_JOB_MISSED

    _scheduler.add_listener(_record_missed_fire, EVENT_JOB_MISSED)
    _scheduler.start()
    logger.info("Scheduler started with %d jobs", len(_scheduler.get_jobs()))
    return _scheduler


def shutdown_scheduler() -> None:
    """Gracefully shut down the scheduler if running."""
    global _scheduler, _scheduler_loop
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Scheduler shut down")
        _scheduler = None
        _scheduler_loop = None


def get_scheduler() -> AsyncIOScheduler | None:
    return _scheduler



def _install_coach_job(job_id: str, run, *, minutes: int, name: str) -> None:
    if _scheduler is None or _scheduler_loop is None:
        return
    from src.runtime_plugins.lifecycle import job_domain

    job_domain(job_id)
    _scheduler.add_job(
        _lifecycle_job(_async_job_wrapper(run, _scheduler_loop, job_id=job_id), job_id=job_id),
        trigger="interval", minutes=minutes, id=job_id, name=name,
        coalesce=True, max_instances=1,
    )


def install_coach_trash_retention(run) -> None:
    """Register the optional Coach retention tick under the live scheduler owner."""
    _install_coach_job("coach_trash_retention", run, minutes=60, name="Coach Trash retention")


def install_coach_checkins(run) -> None:
    """Stage private check-ins under the live scheduler owner."""
    _install_coach_job("coach_checkins", run, minutes=1, name="Coach check-ins")


def remove_coach_jobs() -> None:
    if _scheduler is None:
        return
    for job_id in ("coach_trash_retention", "coach_checkins"):
        if _scheduler.get_job(job_id) is not None:
            _scheduler.remove_job(job_id)


async def sync_scheduled_jobs() -> None:
    if _scheduler is None:
        return

    from src.scheduler.scheduled_jobs import build_cron_trigger, execute_scheduled_job, scheduled_job_repository

    jobs = await scheduled_job_repository.list_jobs(include_disabled=True, limit=None)
    wanted_ids = {job["id"] for job in jobs if job.get("enabled", False)}
    existing_ids = {
        scheduled_job.id.removeprefix("user_cron:")
        for scheduled_job in _scheduler.get_jobs()
        if scheduled_job.id.startswith("user_cron:")
    }

    for stale_job_id in existing_ids - wanted_ids:
        try:
            _scheduler.remove_job(f"user_cron:{stale_job_id}")
        except Exception:
            logger.exception("Failed to remove stale scheduled job %s", stale_job_id)

    if _scheduler_loop is None:
        return

    for job in jobs:
        apscheduler_id = f"user_cron:{job['id']}"
        if not job.get("enabled", False):
            if apscheduler_id in {scheduled_job.id for scheduled_job in _scheduler.get_jobs()}:
                try:
                    _scheduler.remove_job(apscheduler_id)
                except Exception:
                    logger.exception("Failed to remove disabled scheduled job %s", job["id"])
            continue
        try:
            async def _run_scheduled_job(job_id: str = job["id"], job_record: dict[str, Any] = job) -> None:
                slot_utc = None
                if job_record.get("action_type") in {"calendar.observe_due_events.v1", "guardian.run_procedure.v2"}:
                    from src.scheduler.governed_schedules import latest_due_slot

                    slot_utc = latest_due_slot(job_record.get("trigger_spec") or {}, datetime.now(timezone.utc))
                await execute_scheduled_job(job_id, scheduled_slot_utc=slot_utc)

            _scheduler.add_job(
                _lifecycle_job(_async_job_wrapper(
                    _run_scheduled_job,
                    _scheduler_loop,
                    job_id=apscheduler_id,
                ), job_id=apscheduler_id),
                trigger=build_cron_trigger(job),
                id=apscheduler_id,
                name=job["name"],
                replace_existing=True,
                coalesce=True,
                max_instances=1,
            )
        except Exception:
            logger.exception("Failed to register scheduled job %s", job["id"])


def sync_scheduled_jobs_blocking() -> None:
    if _scheduler is None:
        return
    if _scheduler_loop is not None and _scheduler_loop.is_running():
        future = asyncio.run_coroutine_threadsafe(sync_scheduled_jobs(), _scheduler_loop)
        future.result(timeout=5)
        return
    asyncio.run(sync_scheduled_jobs())

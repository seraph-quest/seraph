import logging
from datetime import timedelta, timezone

from src.audit.runtime import log_scheduler_job_event
from src.models.schemas import WSResponse
from src.observer.salience import event_start_utc
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)


def _delivery_value(result) -> str | None:
    delivery_decision = getattr(result, "delivery_decision", None)
    if delivery_decision is not None:
        return delivery_decision.value
    return getattr(result, "value", None)


def _policy_action_value(result) -> str | None:
    action = getattr(result, "action", None)
    if action is not None:
        return action.value
    return None


async def run_calendar_scan() -> None:
    """Scan upcoming calendar events and alert user about imminent ones."""
    logger.info("calendar_scan started")
    started_at = get_clock().perf_counter()

    try:
        from src.observer.manager import context_manager
        ctx = await context_manager.refresh()

        if (ctx.data_quality_reason or "").startswith("observer_inactive:"):
            # #1360: the observer is blocked; the refresh recorded the block and holds no events.
            await log_scheduler_job_event(
                job_name="calendar_scan",
                outcome="skipped",
                details={
                    "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                    "reason": "observer_inactive",
                    "observer_reason": ctx.data_quality_reason.split(":", 1)[1],
                },
            )
            return

        if not ctx.upcoming_events:
            # A source that could not be read is not an empty calendar.
            calendar_failed = bool({"source_degraded:calendar", "source_error:calendar"}
                                   & set((ctx.data_quality_reason or "").split(",")))
            logger.debug("calendar_scan: %s", "calendar unavailable" if calendar_failed else "no upcoming events")
            await log_scheduler_job_event(
                job_name="calendar_scan",
                outcome="skipped",
                details={
                    "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                    "reason": "calendar_unavailable" if calendar_failed else "no_upcoming_events",
                },
            )
            return

        now = get_clock().now(timezone.utc)
        alerts = []

        for event in ctx.upcoming_events:
            start = event_start_utc(event.get("start"))
            if start is None:  # all-day or unreadable: no moment to warn about
                continue

            delta = start - now
            if timedelta(0) < delta <= timedelta(minutes=15):
                alerts.append(event.get("summary", "Upcoming event"))

        if not alerts:
            await log_scheduler_job_event(
                job_name="calendar_scan",
                outcome="skipped",
                details={
                    "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                    "reason": "no_imminent_events",
                    "upcoming_event_count": len(ctx.upcoming_events),
                },
            )
            return

        from src.observer.delivery import deliver_or_queue

        event_list = ", ".join(alerts)
        content = f"Heads up! Starting soon: {event_list}"

        result = await deliver_or_queue(
            WSResponse(
                type="proactive",
                content=content,
                intervention_type="alert",
                urgency=4,
                reasoning="Calendar event starting within 15 minutes",
            )
        )
        await log_scheduler_job_event(
            job_name="calendar_scan",
            outcome="succeeded",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "alert_count": len(alerts),
                "delivery": _delivery_value(result),
                "policy_action": _policy_action_value(result),
            },
        )
        logger.info("calendar_scan: alerted for %d event(s)", len(alerts))
    except Exception as exc:
        await log_scheduler_job_event(
            job_name="calendar_scan",
            outcome="failed",
            details={
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                "error": str(exc),
            },
        )
        logger.exception("calendar_scan failed")

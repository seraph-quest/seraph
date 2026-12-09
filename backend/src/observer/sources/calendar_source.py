"""Calendar context source — Google Calendar via gcsa.

Note: Calendar tools were removed in favour of MCP servers. This observer
source remains for proactive context gathering. If Google credentials are
not present, it silently returns empty data.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from src.audit.runtime import log_integration_event
from src.observer.salience import operator_timezone
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)

# Default credential paths (match Docker mount layout)
_CREDENTIALS_PATH = Path("/app/config/google_credentials.json")
_CALENDAR_TOKEN_PATH = Path("/app/data/google_calendar_token.json")
_KEPT_EVENTS = 3


def _aware(value: datetime, zone: ZoneInfo) -> datetime:
    return value.replace(tzinfo=zone) if value.tzinfo is None else value


def _fetch_events() -> dict:
    """Synchronous calendar fetch (run via asyncio.to_thread)."""
    from gcsa.google_calendar import GoogleCalendar

    if not _CREDENTIALS_PATH.exists():
        return {"upcoming_events": [], "current_event": None}

    calendar = GoogleCalendar(
        credentials_path=str(_CREDENTIALS_PATH),
        token_path=str(_CALENDAR_TOKEN_PATH),
    )

    zone = operator_timezone()
    now = get_clock().now(timezone.utc)
    end = now + timedelta(hours=24)
    # Google orders by start time only when recurring events are expanded; gcsa
    # refuses the request otherwise.
    events = list(calendar.get_events(now, end, order_by="startTime", single_events=True))

    current_event = None
    ranks = []
    for event in events:
        # All-day events have plain dates: never current, never about to start.
        if not (isinstance(event.start, datetime) and isinstance(event.end, datetime)):
            ranks.append(2)
        elif _aware(event.start, zone) > now:
            ranks.append(0)
        else:
            ranks.append(1)
            if now < _aware(event.end, zone):
                current_event = event.summary or "Untitled"
    # Google lists all-day and started events first; the next meetings must not
    # fall off the end of the three that are kept. Kept events stay in order.
    kept = sorted(sorted(range(len(events)), key=lambda index: ranks[index])[:_KEPT_EVENTS])

    upcoming = []
    for event in (events[index] for index in kept):
        event_dict = {
            "summary": event.summary or "Untitled",
            "start": str(event.start),
            "end": str(event.end),
        }
        if event.description:
            event_dict["description"] = event.description[:100]
        upcoming.append(event_dict)

    return {"upcoming_events": upcoming, "current_event": current_event}


# #1360: a refusal by the calendar capability seam is recorded with this source.
_SEAM_STATUS_SOURCE = "capability_seam"


def _empty(reason: str | None = None) -> dict:
    result: dict = {"upcoming_events": [], "current_event": None}
    if reason is not None:
        # The context refresh reports this as ``source_degraded:calendar``.
        result["observer_source_status"] = "degraded"
        result["observer_source_reason"] = reason
    return result


async def _calendar_seam_refusal() -> str | None:
    """Whether the calendar seam admits Google Calendar contact now; a refusal is made visible.

    Decided by the seam module's own ``CapabilitySeam`` (never the registry).
    The seam's boot window (``capability_not_activated`` while attaching) only
    skips. Any other refusal is recorded under ``observer:calendar_context``
    (source ``capability_seam``, one Activity entry per transition into it);
    an admitted contact clears it. A never-attached seam admits and records
    nothing.
    """
    from src.runtime_plugins.adapters import CALENDAR_CONTEXT_STATUS_KEY
    from src.runtime_plugins.calendar_seam import UNAVAILABLE_CODE, calendar_seam

    block = calendar_seam.evaluate()
    try:
        from src.scheduler import job_status

        if block is None:
            if calendar_seam.attached:
                await job_status.clear_source(CALENDAR_CONTEXT_STATUS_KEY, _SEAM_STATUS_SOURCE)
            return None
        if block.reason == "capability_not_activated" and calendar_seam.phase == "attaching":
            return UNAVAILABLE_CODE
        state = await job_status.record_blocked(CALENDAR_CONTEXT_STATUS_KEY, UNAVAILABLE_CODE, block.recovery,
                                                source=_SEAM_STATUS_SOURCE)
        if state["notify"]:
            from src.audit.runtime import log_scheduler_job_event

            await log_scheduler_job_event(job_name=CALENDAR_CONTEXT_STATUS_KEY, outcome="blocked", details={
                "reason": UNAVAILABLE_CODE, "domain": block.domain, "state": block.state,
                "recovery": block.recovery_action})
    except Exception:  # noqa: BLE001 - the refusal stands; capability_runtime still shows the seam block
        logger.warning("Could not record the calendar seam block of the calendar context source", exc_info=True)
    return None if block is None else UNAVAILABLE_CODE


async def gather_calendar() -> dict:
    """Async wrapper — no events if credentials are missing; a failed fetch is also marked degraded.

    Runs only while ``seraph.observer.v1`` is active, and contacts Google only
    while the ``seraph.calendar.v1`` seam admits it (#1360); otherwise it
    returns no events, marked degraded with the reason, and records the block.
    """
    from src.runtime_plugins.adapters import CALENDAR_CONTEXT_STATUS_KEY, refuse_observer_owner

    refusal = await refuse_observer_owner(CALENDAR_CONTEXT_STATUS_KEY)
    if refusal is not None:
        return {**_empty(f"observer_inactive:{refusal.reason}"), "observer_inactive": True}
    if not _CREDENTIALS_PATH.exists():
        await log_integration_event(
            integration_type="observer_source",
            name="calendar",
            outcome="unavailable",
            details={"reason": "missing_credentials"},
        )
        return {"upcoming_events": [], "current_event": None}

    seam_refusal = await _calendar_seam_refusal()
    if seam_refusal is not None:
        return _empty(seam_refusal)

    try:
        result = await asyncio.to_thread(_fetch_events)
        upcoming_events = result.get("upcoming_events", [])
        current_event = result.get("current_event")
        if not upcoming_events and not current_event:
            await log_integration_event(
                integration_type="observer_source",
                name="calendar",
                outcome="empty_result",
                details={
                    "upcoming_event_count": 0,
                    "has_current_event": False,
                },
            )
        else:
            await log_integration_event(
                integration_type="observer_source",
                name="calendar",
                outcome="succeeded",
                details={
                    "upcoming_event_count": len(upcoming_events),
                    "has_current_event": bool(current_event),
                },
            )
        return result
    except Exception as exc:
        await log_integration_event(
            integration_type="observer_source",
            name="calendar",
            outcome="failed",
            details={"error": str(exc)},
        )
        logger.exception("Calendar source failed")
        return _empty("calendar_fetch_failed")

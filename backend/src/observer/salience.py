"""Observer salience and confidence scoring."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config.settings import settings
from src.utils.clock import get_clock


@dataclass(frozen=True)
class ObserverAssessment:
    observer_confidence: str
    salience_level: str
    salience_reason: str
    interruption_cost: str


def operator_timezone() -> ZoneInfo:
    """The operator's configured zone (``settings.user_timezone``); UTC if it is not a valid name."""
    try:
        return ZoneInfo(settings.user_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def event_start_utc(value: object) -> datetime | None:
    """When a calendar event's ``start`` text happens, in UTC; the one meaning every reader uses (#1361).

    A time without an offset is in the operator's zone. ``None`` for anything
    that names no moment: an all-day event's plain date, or unreadable text.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        date.fromisoformat(value)
        return None
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=operator_timezone())
    return parsed.astimezone(timezone.utc)


def _has_upcoming_event_soon(upcoming_events: list[dict]) -> bool:
    now = get_clock().now(timezone.utc)
    for event in upcoming_events[:3]:
        parsed = event_start_utc(event.get("start"))
        if parsed is None:
            continue
        delta_seconds = (parsed - now).total_seconds()
        if 0 <= delta_seconds <= 60 * 60:
            return True
    return False


def derive_observer_assessment(
    *,
    current_event: str | None,
    upcoming_events: list[dict],
    recent_git_activity: list[dict] | None,
    active_goals_summary: str,
    active_window: str | None,
    screen_context: str | None,
    data_quality: str,
    user_state: str,
    interruption_mode: str,
    attention_budget_remaining: int,
) -> ObserverAssessment:
    has_active_goals = bool(active_goals_summary.strip())
    has_recent_git_activity = bool(recent_git_activity)
    has_screen_activity = bool((screen_context or "").strip() or (active_window or "").strip())

    if data_quality == "good":
        observer_confidence = "grounded"
    elif data_quality == "degraded":
        observer_confidence = "partial"
    else:
        observer_confidence = "degraded"

    upcoming_event_soon = _has_upcoming_event_soon(upcoming_events)
    aligned_work_activity = has_active_goals and has_recent_git_activity and has_screen_activity

    if current_event:
        salience_level = "high"
        salience_reason = "current_event"
    elif upcoming_event_soon:
        salience_level = "high"
        salience_reason = "upcoming_event"
    elif aligned_work_activity:
        salience_level = "high"
        salience_reason = "aligned_work_activity"
    elif has_active_goals:
        salience_level = "medium"
        salience_reason = "active_goals"
    elif has_recent_git_activity:
        salience_level = "medium"
        salience_reason = "recent_git_activity"
    elif has_screen_activity:
        salience_level = "medium"
        salience_reason = "screen_activity"
    else:
        salience_level = "low"
        salience_reason = "background"

    if (
        user_state in {"deep_work", "in_meeting"}
        or interruption_mode == "focus"
        or current_event is not None
        or upcoming_event_soon
        or attention_budget_remaining <= 1
    ):
        interruption_cost = "high"
    elif user_state in {"away", "winding_down"}:
        interruption_cost = "medium"
    else:
        interruption_cost = "low"

    return ObserverAssessment(
        observer_confidence=observer_confidence,
        salience_level=salience_level,
        salience_reason=salience_reason,
        interruption_cost=interruption_cost,
    )

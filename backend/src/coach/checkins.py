"""Pure Coach check-in selection. The caller owns held work and delivery."""

from dataclasses import dataclass
from datetime import date, datetime, time

from src.observer.user_state import InterruptionMode, UserState


@dataclass(frozen=True)
class CheckinPlan:
    # Retain this day in the existing held-work path until delivery or replacement.
    day: date | None
    eligible: bool


def plan_checkin(
    local_now: datetime,
    preferred_time: time,
    *,
    held_day: date | None,
    last_answered_day: date | None,
    last_delivered_day: date | None,
    local_presence: bool,
    state: UserState,
    mode: InterruptionMode,
) -> CheckinPlan:
    """Decide one kind for the operator's local date.

    The caller supplies presence from the cockpit or daemon only. A due day
    replaces the existing held day, even while presence blocks delivery.
    Before the next preference time, an already-held day can still be offered.
    Both journal markers are the newest known local date for this kind.
    """
    if local_now.utcoffset() is None or preferred_time.tzinfo is not None:
        raise ValueError("Check-ins need an aware local instant and a wall-clock preference.")

    today = local_now.date()
    day = held_day
    if local_now.time() >= preferred_time and (day is None or day < today):
        day = today

    if day is None or day > today:
        return CheckinPlan(day, False)
    if any(marker is not None and marker >= day for marker in (last_answered_day, last_delivered_day)):
        return CheckinPlan(None, False)

    eligible = (
        local_presence
        and state in {UserState.available, UserState.transitioning, UserState.winding_down}
        and mode in {InterruptionMode.active, InterruptionMode.balanced}
    )
    return CheckinPlan(day, eligible)

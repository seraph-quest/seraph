"""Pure Coach check-in selection. The caller owns held work and delivery."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time
from enum import StrEnum

from src.observer.user_state import InterruptionMode, UserState

from .rhythm import activity_day


class CheckinKind(StrEnum):
    morning = "morning"
    evening = "evening"


def checkin_answer_day(kind: CheckinKind, local_at: datetime) -> date:
    """Bind the canonical answer marker to Keel's activity date."""
    return activity_day(kind, local_at)


@dataclass(frozen=True)
class RehearsalCandidate:
    principle_id: str
    confirmed: bool
    active: bool
    last_rehearsed_at_ms: int | None
    uses: int
    updated_at_ms: int


def morning_principle(candidates: Iterable[RehearsalCandidate]) -> str | None:
    """Rank the caller's current, non-deleted principle projections as Keel does."""
    selected = min(
        (candidate for candidate in candidates if candidate.confirmed and candidate.active),
        default=None,
        key=lambda candidate: (
            candidate.last_rehearsed_at_ms is not None,
            candidate.last_rehearsed_at_ms,
            -candidate.uses,
            -candidate.updated_at_ms,
            candidate.principle_id,
        ),
    )
    return selected.principle_id if selected is not None else None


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
        and state in {UserState.available, UserState.transitioning}
        and mode in {InterruptionMode.active, InterruptionMode.balanced}
    )
    return CheckinPlan(day, eligible)

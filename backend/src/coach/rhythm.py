"""Keel-compatible Coach activity dates and exercise cells (Keel b3fbfe8)."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum


_EVENING_SPILL_HOUR = 4
_DISPLAY_GRACE_DAYS = 2


class RhythmCell(StrEnum):
    done = "done"
    due = "due"
    missed = "missed"
    rest = "rest"
    none = "none"


@dataclass(frozen=True)
class ExerciseEvent:
    due_at: datetime
    resolved_day: date | None = None


def activity_day(exercise: str, local_at: datetime) -> date:
    """Assign evening and acted-as completions before 04:00 to yesterday."""
    if local_at.utcoffset() is None:
        raise ValueError("Coach activity needs an aware local instant.")
    if exercise in {"evening", "acted_as"} and local_at.hour < _EVENING_SPILL_HOUR:
        return local_at.date() - timedelta(days=1)
    return local_at.date()


def daily_cell(
    exercise: str,
    day: date,
    *,
    local_now: datetime,
    started: date,
    completed: frozenset[date],
    rest_days: frozenset[int],
) -> RhythmCell:
    today = local_now.date()
    if day in completed:
        return RhythmCell.done
    if day < started or day > today:
        return RhythmCell.none
    if day.weekday() in rest_days:
        return RhythmCell.rest
    # A preference set late on its first day is never scored as a miss.
    if day == started and day != today:
        return RhythmCell.none
    if day == today or day == activity_day(exercise, local_now):
        return RhythmCell.due
    return RhythmCell.missed


def weekly_cell(
    day: date,
    *,
    today: date,
    started: date,
    times: int,
    completed: frozenset[date],
) -> RhythmCell:
    if not 1 <= times <= 6:
        raise ValueError("Weekly Coach rhythms require one to six days.")
    if day in completed:
        return RhythmCell.done
    if day < started or day > today:
        return RhythmCell.none

    weekday = day.weekday()
    week_start = day - timedelta(days=weekday)
    done = sum(week_start <= completion <= day for completion in completed)
    if day == today and done < times and 7 - weekday <= (times - done) * 2:
        return RhythmCell.due
    if day < today and weekday == 6 and week_start >= started and done < times:
        return RhythmCell.missed
    return RhythmCell.none


def event_cell(
    day: date,
    *,
    local_now: datetime,
    started: date,
    completed: frozenset[date],
    events: tuple[ExerciseEvent, ...],
) -> RhythmCell:
    today = local_now.date()
    if day in completed:
        return RhythmCell.done
    if day < started or day > today:
        return RhythmCell.none

    if local_now.utcoffset() is None:
        raise ValueError("Coach events need an aware local instant.")
    now_utc = local_now.astimezone(timezone.utc)
    open_days: list[date] = []
    for event in events:
        if event.due_at.utcoffset() is None:
            raise ValueError("Coach event deadlines need an aware instant.")
        due_local = event.due_at.astimezone(local_now.tzinfo)
        due_day = due_local.date()
        if due_day > day or (event.resolved_day is not None and event.resolved_day <= day):
            continue
        # Compare absolute instants: wall clock may repeat during a DST fold.
        if day == today and event.due_at.astimezone(timezone.utc) > now_utc:
            continue
        open_days.append(due_day)

    if any((day - due_day).days >= _DISPLAY_GRACE_DAYS for due_day in open_days):
        return RhythmCell.missed
    if day == today and open_days:
        return RhythmCell.due
    return RhythmCell.none


def free_cell(day: date, *, completed: frozenset[date]) -> RhythmCell:
    return RhythmCell.done if day in completed else RhythmCell.none

from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

import pytest

from src.coach.checkins import (
    CheckinKind, CheckinPlan, RehearsalCandidate, checkin_answer_day, morning_principle, plan_checkin,
)
from src.coach.rhythm import ExerciseEvent, RhythmCell, activity_day, daily_cell, event_cell, free_cell, weekly_cell
from src.observer.user_state import InterruptionMode, UserState
from src.utils.clock import get_clock
from tests.support.clock import use_fake_clock


def test_preference_and_replacement_use_local_days_without_expiring_held_work():
    zone = ZoneInfo("Europe/Warsaw")
    start = datetime(2026, 12, 10, 7, 59, tzinfo=zone).timestamp()
    args = {
        "held_day": None,
        "last_answered_day": None,
        "last_delivered_day": None,
        "local_presence": True,
        "state": UserState.available,
        "mode": InterruptionMode.balanced,
    }

    def observe():
        return plan_checkin(get_clock().now(zone), time(8), **args)

    with use_fake_clock(start=start) as clock:
        assert observe() == CheckinPlan(None, False)
        clock.advance(60)
        first = date(2026, 12, 10)
        args["state"] = UserState.in_meeting
        assert observe() == CheckinPlan(first, False)
        args["held_day"] = first
        clock.advance(23 * 3600 + 59 * 60)
        args["state"] = UserState.available
        assert observe() == CheckinPlan(first, True)
        clock.advance(60)
        second = date(2026, 12, 11)
        assert observe() == CheckinPlan(second, True)
        args["last_answered_day"] = second
        assert observe() == CheckinPlan(None, False)
        args["last_answered_day"] = None
        args["last_delivered_day"] = second
        assert observe() == CheckinPlan(None, False)


def test_held_day_survives_more_than_24_hours_before_next_preference_at_dst_fallback():
    zone = ZoneInfo("Europe/Warsaw")
    start = datetime(2026, 10, 24, 8, tzinfo=zone).timestamp()
    day = date(2026, 10, 24)
    with use_fake_clock(start=start) as clock:
        clock.advance(24 * 3600 + 30 * 60)
        now = get_clock().now(zone)
        assert now.date() == date(2026, 10, 25) and now.time() == time(7, 30)
        assert plan_checkin(
            now, time(8), held_day=day, last_answered_day=None, last_delivered_day=None,
            local_presence=True, state=UserState.available, mode=InterruptionMode.active,
        ) == CheckinPlan(day, True)


@pytest.mark.parametrize(
    ("present", "state", "mode", "eligible"),
    [
        (True, UserState.away, InterruptionMode.active, False),
        (True, UserState.deep_work, InterruptionMode.active, False),
        (True, UserState.in_meeting, InterruptionMode.active, False),
        (True, UserState.available, InterruptionMode.focus, False),
        (False, UserState.available, InterruptionMode.active, False),
        (True, UserState.transitioning, InterruptionMode.balanced, True),
        (True, UserState.winding_down, InterruptionMode.balanced, False),
    ],
)
def test_presence_is_required_even_after_the_preference(present, state, mode, eligible):
    now = datetime(2026, 12, 11, 21, tzinfo=timezone.utc)
    result = plan_checkin(
        now, time(18), held_day=None, last_answered_day=None, last_delivered_day=None,
        local_presence=present, state=state, mode=mode,
    )
    assert result == CheckinPlan(now.date(), eligible)


def test_evening_activity_uses_the_local_four_am_boundary_including_dst():
    zone = ZoneInfo("Europe/Warsaw")
    midnight = datetime(2026, 10, 25, 2, 30, tzinfo=zone)
    after_fold = midnight.replace(fold=1)
    cutoff = midnight.replace(hour=4, minute=0)
    assert activity_day("evening", after_fold) == date(2026, 10, 24)
    assert activity_day("acted_as", midnight) == date(2026, 10, 24)
    assert activity_day("morning", after_fold) == date(2026, 10, 25)
    assert activity_day("evening", cutoff) == date(2026, 10, 25)


def test_daily_rest_first_day_and_evening_spill():
    now = datetime(2026, 12, 11, 0, 15, tzinfo=timezone.utc)
    first, rest, yesterday = date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)
    args = dict(local_now=now, started=first, completed=frozenset(), rest_days=frozenset({2}))
    assert daily_cell("morning", first, **args) == RhythmCell.none
    assert daily_cell("morning", rest, **args) == RhythmCell.rest
    assert daily_cell("morning", yesterday, **args) == RhythmCell.missed
    assert daily_cell("evening", yesterday, **args) == RhythmCell.due
    assert daily_cell("evening", yesterday, **{**args, "started": yesterday}) == RhythmCell.none
    assert daily_cell("morning", now.date(), **args) == RhythmCell.due
    assert daily_cell("morning", rest, **{**args, "completed": frozenset({rest})}) == RhythmCell.done


def test_weekly_pacing_and_only_full_weeks_count_as_missed():
    monday, sunday = date(2026, 12, 7), date(2026, 12, 13)
    wednesday = date(2026, 12, 9)
    assert weekly_cell(monday, today=monday, started=monday, times=3, completed=frozenset()) == RhythmCell.none
    assert weekly_cell(wednesday, today=wednesday, started=monday, times=3, completed=frozenset()) == RhythmCell.due
    assert weekly_cell(sunday, today=date(2026, 12, 14), started=monday, times=3, completed=frozenset()) == RhythmCell.missed
    assert weekly_cell(sunday, today=date(2026, 12, 14), started=wednesday, times=3, completed=frozenset()) == RhythmCell.none


def test_event_grace_is_display_only_and_never_appears_before_due_instant():
    zone = ZoneInfo("Europe/Warsaw")
    due_at = datetime(2026, 10, 25, 2, 30, tzinfo=zone, fold=1)
    args = dict(started=date(2026, 10, 24), completed=frozenset(), events=(ExerciseEvent(due_at),))
    assert event_cell(due_at.date(), local_now=due_at.replace(fold=0), **args) == RhythmCell.none
    assert event_cell(due_at.date(), local_now=due_at, **args) == RhythmCell.due
    two_days_later = due_at.replace(day=27)
    assert event_cell(two_days_later.date(), local_now=two_days_later, **args) == RhythmCell.missed
    resolved = ExerciseEvent(due_at, two_days_later.date())
    assert event_cell(two_days_later.date(), local_now=two_days_later, **{**args, "events": (resolved,)}) == RhythmCell.none
    assert free_cell(two_days_later.date(), completed=frozenset()) == RhythmCell.none


def test_evening_answer_before_four_suppresses_the_held_previous_day():
    zone = ZoneInfo("Europe/Warsaw")
    answered_at = datetime(2026, 12, 12, 3, 59, tzinfo=zone)
    previous = date(2026, 12, 11)
    assert checkin_answer_day(CheckinKind.evening, answered_at) == previous
    assert checkin_answer_day(CheckinKind.morning, answered_at) == answered_at.date()
    assert checkin_answer_day(CheckinKind.evening, answered_at.replace(hour=4, minute=0)) == answered_at.date()

    args = dict(
        held_day=previous, last_delivered_day=None, local_presence=True,
        state=UserState.available, mode=InterruptionMode.active,
    )
    assert plan_checkin(answered_at, time(18), last_answered_day=None, **args) == CheckinPlan(previous, True)
    assert plan_checkin(
        answered_at, time(18), last_answered_day=checkin_answer_day(CheckinKind.evening, answered_at), **args,
    ) == CheckinPlan(None, False)


def test_morning_rehearsal_uses_only_active_confirmed_principles_and_keel_ordering():
    ignored = (
        RehearsalCandidate("draft", False, True, None, 100, 100),
        RehearsalCandidate("retired", True, False, None, 100, 100),
    )
    older = RehearsalCandidate("old", True, True, 10, 1, 100)
    recent = RehearsalCandidate("recent", True, True, 11, 900, 500)
    seldom_used = RehearsalCandidate("seldom", True, True, None, 1, 500)
    more_used = RehearsalCandidate("frequent", True, True, None, 3, 50)
    current = RehearsalCandidate("updated", True, True, None, 3, 51)
    assert morning_principle(ignored) is None
    assert morning_principle((*ignored, recent, older)) == "old"
    assert morning_principle((*ignored, recent, older, seldom_used)) == "seldom"
    assert morning_principle((*ignored, seldom_used, current, more_used)) == "updated"

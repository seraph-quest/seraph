"""Someone who is away stays away until there is real activity: time, a refresh or a restart is none."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from src.db.models import NativeNotificationOutbox, UserProfile
from src.observer.insight_queue import insight_queue
from src.observer.manager import context_manager
from src.scheduler.connection_manager import BroadcastResult
from src.utils.background import drain_tracked_tasks
from tests.support.clock import use_fake_clock

QUARTER = 15 * 60
EVENING = datetime(2026, 3, 10, 20, 0, tzinfo=timezone.utc)
NOTES = ("Review the launch notes.", "Reply to the design question.")


class _Night:
    """Quarter-hourly refreshes on the fake clock, and everything that was sent."""

    def __init__(self, clock, async_db, transport, monkeypatch):
        self.clock, self.async_db, self.transport = clock, async_db, transport
        self.broadcasts: list[str] = []
        self.event = None

        async def broadcast(message):
            self.broadcasts.append(message.content)
            return BroadcastResult(attempted_connections=1, delivered_connections=1, failed_connections=0)

        cockpit = int(transport == "cockpit")
        monkeypatch.setattr("src.scheduler.connection_manager.ws_manager", SimpleNamespace(
            broadcast=broadcast, active_count=cockpit, connects=cockpit))
        monkeypatch.setattr("src.observer.delivery._active_channel_adapters", lambda: {"websocket", "native_notification"})
        monkeypatch.setattr("src.observer.sources.calendar_source.gather_calendar", AsyncMock(
            side_effect=lambda: {"upcoming_events": [], "current_event": self.event}))

    async def refresh(self) -> str:
        if self.transport == "daemon":
            context_manager.update_screen_context(None, None)  # connected, but it saw no input
        state = (await context_manager.refresh()).user_state
        await drain_tracked_tasks()
        return state

    async def pass_hours(self, hours) -> list[str]:
        states = []
        for _ in range(int(hours * 4)):
            self.clock.advance(QUARTER)
            states.append(await self.refresh())
        return states

    async def sent(self) -> str:
        async with self.async_db() as db:
            rows = (await db.execute(select(NativeNotificationOutbox))).scalars().all()
        return "\n".join([*self.broadcasts, *(row.body for row in rows)])


@pytest.fixture(params=["cockpit", "daemon"])
async def night(request, async_db, monkeypatch):
    with use_fake_clock(start=EVENING.timestamp()) as clock:
        yield _Night(clock, async_db, request.param, monkeypatch)


async def _hold_notes():
    for note in NOTES:
        await insight_queue.enqueue(note)


async def _each_sent_once(night):
    for _ in range(3):
        await night.refresh()
        text = await night.sent()
        assert [text.count(note) for note in NOTES] == [1, 1]
    assert await insight_queue.count() == 0


def _chat():
    context_manager.update_last_interaction()


def _input():
    context_manager.update_screen_context("Safari", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("activity", [_chat, _input])
async def test_nothing_goes_out_overnight_until_the_user_is_back(night, activity):
    _chat()
    await _hold_notes()
    states = await night.pass_hours(13)
    assert states[0] == "winding_down" and set(states[2:]) == {"away"}
    assert await night.sent() == "" and await insight_queue.count() == 2
    activity()
    assert await night.refresh() == "transitioning"
    await _each_sent_once(night)


@pytest.mark.asyncio
async def test_focus_that_ended_in_the_evening_sends_at_the_return(night):
    _chat()
    context_manager.update_interruption_mode("focus")
    await _hold_notes()
    await night.refresh()
    context_manager.update_interruption_mode("balanced")
    await night.pass_hours(13)
    assert await night.sent() == ""
    _input()
    await night.refresh()
    await _each_sent_once(night)


@pytest.mark.asyncio
async def test_a_restart_is_not_a_return(night):
    await _hold_notes()
    context_manager.use_saved_modes(UserProfile(id="singleton"))
    assert set(await night.pass_hours(13)) == {"away"}
    assert await night.sent() == "" and await insight_queue.count() == 2
    _input()
    await night.refresh()
    await _each_sent_once(night)


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True])
async def test_a_calendar_event_that_ends_at_night_is_not_a_return(night, restarted):
    _chat()
    await _hold_notes()
    if restarted:
        context_manager._context.last_interaction = None
        context_manager.use_saved_modes(UserProfile(id="singleton"))
    await night.pass_hours(6)
    night.event = "Maintenance window"
    assert set(await night.pass_hours(1)) == {"in_meeting"}
    night.event = None
    assert set(await night.pass_hours(1)) == {"away"}
    assert await night.sent() == ""


@pytest.mark.asyncio
async def test_after_a_meeting_the_messages_go_out_once_the_user_is_active(night):
    night.clock.advance(14 * 3600)  # 10:00
    _chat()
    await _hold_notes()
    night.event = "Design review"
    await night.pass_hours(1)
    night.event = None
    assert await night.refresh() == "away" and await night.sent() == ""
    _input()
    assert await night.refresh() == "transitioning"
    await _each_sent_once(night)


@pytest.mark.asyncio
async def test_a_meeting_the_user_worked_through_ends_in_a_delivery(night):
    night.clock.advance(14 * 3600)
    await _hold_notes()
    night.event = "Design review"
    await night.pass_hours(1)
    _input()
    night.event = None
    assert await night.refresh() == "transitioning"
    await _each_sent_once(night)


@pytest.mark.asyncio
async def test_a_return_the_daemon_was_silent_at_is_made_up_for_at_its_next_post(async_db, monkeypatch):
    """The daemon counts as connected for 30 s after a post, and a refresh rarely falls in that time."""
    with use_fake_clock(start=EVENING.timestamp()) as clock:
        night = _Night(clock, async_db, "none", monkeypatch)
        _chat()
        await _hold_notes()
        await night.pass_hours(13)
        _input()
        clock.advance(60)
        assert await night.refresh() == "transitioning" and await night.sent() == ""
        context_manager.update_screen_context("iTerm2", None)  # now in deep work
        await drain_tracked_tasks()
        assert await night.sent() == ""
        context_manager.update_screen_context("Mail", None)
        await drain_tracked_tasks()
        await _each_sent_once(night)


@pytest.mark.asyncio
async def test_a_night_away_is_one_observed_change(night):
    from src.db.models import MemoryEpisode

    async def episodes():
        async with night.async_db() as db:
            return len((await db.execute(select(MemoryEpisode))).scalars().all())

    _chat()
    await night.pass_hours(1)
    before = await episodes()
    states = await night.pass_hours(2)
    assert set(states) == {"away"} and await episodes() == before


@pytest.mark.asyncio
async def test_a_mode_change_and_a_rest_message_are_activity(client):
    context_manager._context.user_state = "away"
    assert context_manager.get_context().last_interaction is None
    assert (await client.put("/api/settings/interruption-mode", json={"mode": "active"})).status_code == 200
    assert context_manager.get_context().last_interaction is not None
    context_manager._context.last_interaction = None
    with patch("src.api.chat.enter_chat_route", AsyncMock(return_value=({"reason": "blocked"}, "blocked", False))):
        await client.post("/api/chat", json={"message": "Hello"})
    assert context_manager.get_context().last_interaction is not None


@pytest.mark.asyncio
async def test_reading_saved_modes_or_a_screen_text_is_not_activity(async_db):
    context_manager.use_strictest_modes()
    assert context_manager.get_context().user_state == "away"
    await context_manager.restore_saved_modes(UserProfile(id="singleton", interruption_mode="balanced"))
    context_manager.update_screen_context(None, "Some text")
    assert context_manager._last_activity() is None
    assert (await context_manager.refresh()).user_state == "away"

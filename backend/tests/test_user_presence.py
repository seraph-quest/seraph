"""Someone who is away stays away until there is real activity: time, a refresh or a restart is none."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.db.models import GuardianIntervention, NativeNotificationOutbox, Session, UserProfile
from src.models.schemas import WSResponse
from src.observer.delivery import deliver_or_queue
from src.observer.insight_queue import insight_queue
from src.observer.manager import context_manager
from src.scheduler.connection_manager import BroadcastResult
from src.security.trust_contract import PrincipalType, TrustPrincipal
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

        cockpit = int(transport == "cockpit")

        async def broadcast(message):
            if cockpit:
                self.broadcasts.append(message.content)
            return BroadcastResult(
                attempted_connections=cockpit, delivered_connections=cockpit, failed_connections=0)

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

    def user_returns(self) -> None:
        """In the cockpit the user writes; without it the daemon sees them."""
        _chat() if self.transport == "cockpit" else _input()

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
        if night.transport == "cockpit":
            assert [night.broadcasts[0].count(note) for note in NOTES] == [1, 1]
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
    night.user_returns()
    await night.refresh()
    await _each_sent_once(night)


@pytest.mark.asyncio
async def test_a_restart_is_not_a_return(night):
    await _hold_notes()
    context_manager.use_saved_modes(UserProfile(id="singleton"))
    assert set(await night.pass_hours(13)) == {"away"}
    assert await night.sent() == "" and await insight_queue.count() == 2
    night.user_returns()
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
    night.user_returns()
    assert await night.refresh() == "transitioning"
    await _each_sent_once(night)


@pytest.mark.asyncio
async def test_a_meeting_the_user_worked_through_ends_in_a_delivery(night):
    night.clock.advance(14 * 3600)
    await _hold_notes()
    night.event = "Design review"
    await night.pass_hours(1)
    night.user_returns()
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
async def test_a_mode_change_is_activity_and_a_refused_message_is_not(client):
    assert context_manager.get_context().last_interaction is None
    assert (await client.put("/api/settings/interruption-mode", json={"mode": "active"})).status_code == 200
    assert context_manager.get_context().last_interaction is not None
    context_manager._context.last_interaction = None
    with patch("src.api.chat.enter_chat_route", AsyncMock(return_value=({"reason": "blocked"}, "blocked", False))):
        assert (await client.post("/api/chat", json={"message": "Hello"})).status_code == 503
    assert context_manager.get_context().last_interaction is None


@pytest.mark.asyncio
async def test_reading_saved_modes_or_a_screen_text_is_not_activity(async_db):
    context_manager.use_strictest_modes()
    assert context_manager.get_context().user_state == "away"
    await context_manager.restore_saved_modes(UserProfile(id="singleton", interruption_mode="balanced"))
    context_manager.update_screen_context(None, "Some text")
    assert context_manager._last_activity() is None
    assert (await context_manager.refresh()).user_state == "away"


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["Safari", "iTerm2"])
async def test_messages_outlast_a_weekend_away(night, window):
    """Their 24 hours do not run out while the user is away, with an IDE left in front or an event meanwhile."""
    context_manager.update_screen_context(window, None)
    await _hold_notes()
    await night.pass_hours(30)
    night.event = "Maintenance window"
    await night.pass_hours(1)
    night.event = None
    await night.pass_hours(30)
    assert await night.sent() == "" and await insight_queue.count() == 2
    _input()
    await night.refresh()
    await _each_sent_once(night)


@pytest.mark.asyncio
async def test_messages_outlast_an_event_that_spans_their_expiry(night):
    night.clock.advance(14 * 3600)  # 10:00
    _input()
    await _hold_notes()
    await night.pass_hours(23.5)
    night.event = "Design review"
    await night.pass_hours(1)
    assert await insight_queue.count() == 2 and len(await insight_queue.peek_all()) == 2
    night.event = None
    night.user_returns()
    await night.refresh()
    await _each_sent_once(night)


@pytest.mark.asyncio
async def test_coming_back_renews_only_what_expired_meanwhile(async_db):
    with use_fake_clock(start=EVENING.timestamp()) as clock:
        old = await insight_queue.enqueue("Old note")
        clock.advance(20 * 3600)
        new = await insight_queue.enqueue("New note")
        clock.advance(5 * 3600)
        await insight_queue.restart_expiry(only_expired=True)
        assert {row.id for row in await insight_queue.peek_all()} == {old.id, new.id}
        clock.advance(20 * 3600)
        assert [row.id for row in await insight_queue.peek_all()] == [old.id]
        clock.advance(5 * 3600)
        assert await insight_queue.peek_all() == []


@pytest.mark.asyncio
async def test_messages_that_cannot_be_renewed_keep_the_user_away_until_they_can(async_db):
    context_manager.use_saved_modes(UserProfile(id="singleton"))
    _chat()
    with patch.object(insight_queue, "restart_expiry", AsyncMock(side_effect=RuntimeError("locked"))):
        assert (await context_manager.refresh()).user_state == "away"
    assert (await context_manager.refresh()).user_state == "transitioning"


@pytest.mark.asyncio
async def test_a_window_without_seen_input_is_not_activity(client):
    body = {"active_window": "Safari", "user_present": False}
    assert (await client.post("/api/observer/context", json=body)).status_code == 200
    assert context_manager.get_context().active_window == "Safari"
    assert context_manager._last_activity() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("method, path, body", [
    ("put", "/api/settings/tool-policy-mode", {"mode": "safe"}),
    ("put", "/api/settings/mcp-policy-mode", {"mode": "disabled"}),
    ("put", "/api/settings/approval-mode", {"mode": "high_risk"}),
    ("post", "/api/goals", {"title": "Ship the release"}),
    ("patch", "/api/goals/missing", {"title": "Ship the release"}),
    ("delete", "/api/goals/missing", None),
    ("post", "/api/approvals/missing/approve", None),
    ("post", "/api/approvals/missing/deny", None),
    ("post", "/api/approvals/missing/revoke", {"expected_revision": 1}),
])
async def test_what_the_operator_does_in_the_cockpit_is_activity(client, method, path, body):
    for read in ("/api/goals", "/api/approvals/pending", "/api/settings/tool-policy-mode"):
        await client.get(read)
    assert context_manager._last_activity() is None
    response = await client.request(method, path, json=body)
    assert response.status_code in {200, 201, 404}, response.text
    assert context_manager._last_activity() is not None


async def _job_says(job, *, session_id=None, **message):
    """Deliver as the scheduler job ``job``, with the principal the scheduler binds."""
    tokens = set_runtime_context(None, "high_risk", trust_principal=TrustPrincipal(
        principal_id=f"service:scheduler:{job}", principal_type=PrincipalType.SERVICE, job_id=f"scheduler:{job}:test"))
    try:
        await deliver_or_queue(WSResponse(**message), session_id=session_id)
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_what_a_scheduler_job_said_meanwhile_reaches_the_user_on_every_transport(night):
    """The scheduler is not a user: its messages are for whoever is there, in the cockpit too."""
    night.clock.advance(14 * 3600)  # 10:00
    context_manager.use_saved_modes(UserProfile(id="singleton"))
    await night.refresh()
    for note in NOTES:
        await _job_says("calendar_scan", type="proactive", content=note, intervention_type="alert", urgency=4)
    assert await night.sent() == "" and await insight_queue.count() == 2
    night.user_returns()
    await night.refresh()
    await _each_sent_once(night)


@pytest.mark.asyncio
async def test_a_goal_state_without_text_is_not_held(async_db):
    """It would be an empty line in the bundle, and the next goal check sends the current state."""
    context_manager.use_saved_modes(UserProfile(id="singleton"))
    await _job_says("goal_check", type="ambient", content="", intervention_type="ambient", state="on_track")
    assert await insight_queue.count() == 0
    async with async_db() as db:
        assert [row.latest_outcome for row in (await db.execute(select(GuardianIntervention))).scalars()] == ["silenced"]


@pytest.mark.asyncio
async def test_a_held_message_for_one_conversation_is_never_broadcast(async_db, monkeypatch):
    with use_fake_clock(start=EVENING.timestamp()) as clock:
        night = _Night(clock, async_db, "cockpit", monkeypatch)
        clock.advance(14 * 3600)  # 10:00
        context_manager.use_saved_modes(UserProfile(id="singleton"))
        await night.refresh()
        async with async_db() as db:
            db.add(Session(id="private", title="Private", owner_principal_id="operator"))
        await _job_says("calendar_scan", session_id="private", type="proactive", content=NOTES[0],
                        intervention_type="alert", urgency=4)
        assert [row.owner_principal_id for row in await insight_queue.peek_all()] == ["operator"]
        _chat()
        assert await night.refresh() == "transitioning"
        assert night.broadcasts == [] and await insight_queue.count() == 1

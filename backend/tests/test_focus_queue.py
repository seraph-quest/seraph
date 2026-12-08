"""Queued messages and focus mode: held while focus is on, sent exactly once after it ends."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, update

from src.db.models import QueuedInsight
from src.observer.insight_queue import insight_queue
from src.observer.manager import context_manager
from src.scheduler.connection_manager import BroadcastResult
from src.utils.background import drain_tracked_tasks


@pytest.fixture
def sent(monkeypatch):
    """Every bundle text sent to the browser."""
    texts: list[str] = []

    async def broadcast(message):
        texts.append(message.content)
        return BroadcastResult(attempted_connections=1, delivered_connections=1, failed_connections=0)

    monkeypatch.setattr("src.scheduler.connection_manager.ws_manager", SimpleNamespace(
        broadcast=broadcast, active_count=1, connects=1))
    monkeypatch.setattr("src.observer.delivery._active_channel_adapters", lambda: {"websocket"})
    monkeypatch.setattr("src.observer.sources.time_source.gather_time", lambda: {
        "time_of_day": "morning", "day_of_week": "Monday", "is_working_hours": True})
    monkeypatch.setattr("src.observer.sources.calendar_source.gather_calendar", AsyncMock(return_value={
        "upcoming_events": [], "current_event": None}))
    context_manager.update_last_interaction()  # the user is present throughout
    return texts


async def _meeting_ends():
    context_manager._context.user_state = "in_meeting"
    await context_manager.refresh()
    assert context_manager.get_context().user_state in {"available", "transitioning"}
    await drain_tracked_tasks()


async def _set_mode(client, mode):
    assert (await client.put("/api/settings/interruption-mode", json={"mode": mode})).status_code == 200
    await drain_tracked_tasks()


def _native(monkeypatch):
    """Native notifications only, with the daemon connected."""
    from src.observer import delivery

    monkeypatch.setattr(delivery, "_active_channel_adapters", lambda: {"native_notification"})
    context_manager.update_screen_context("Safari", None)


async def _age_queue(async_db, hours):
    async with async_db() as db:
        db.add(QueuedInsight(content="Old note", created_at=datetime.now(timezone.utc) - timedelta(hours=hours)))


@pytest.mark.asyncio
async def test_a_meeting_that_ends_in_focus_sends_nothing_until_focus_ends(client, async_db, sent):
    await insight_queue.enqueue("Review the launch notes.")
    await _set_mode(client, "focus")
    await _meeting_ends()
    assert sent == [] and await insight_queue.count() == 1
    await _set_mode(client, "balanced")
    assert len(sent) == 1 and "Review the launch notes." in sent[0]
    assert await insight_queue.count() == 0
    await _set_mode(client, "focus")
    await _set_mode(client, "active")
    await _meeting_ends()
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_focus_that_ends_during_a_meeting_waits_for_the_meeting(client, async_db, sent):
    await insight_queue.enqueue("Review the launch notes.")
    await _set_mode(client, "focus")
    context_manager._context.user_state = "in_meeting"
    await _set_mode(client, "balanced")
    assert sent == [] and await insight_queue.count() == 1
    await _meeting_ends()
    assert len(sent) == 1 and await insight_queue.count() == 0


@pytest.mark.asyncio
async def test_other_mode_changes_send_nothing(client, async_db, sent):
    await insight_queue.enqueue("Review the launch notes.")
    await _set_mode(client, "active")
    await _set_mode(client, "balanced")
    assert sent == [] and await insight_queue.count() == 1


@pytest.mark.asyncio
async def test_focus_that_ends_while_the_meeting_end_is_recorded_still_sends_once(async_db, sent, monkeypatch):
    """Neither the refresh nor the mode change may leave the delivery to the other."""
    await insight_queue.enqueue("Review the launch notes.")
    context_manager.update_interruption_mode("focus")

    async def end_focus(*, task_name, **_kwargs):
        if task_name == "observer_context_refresh":
            # A delivery the refresh already started runs to its end first.
            await drain_tracked_tasks()
            context_manager.update_interruption_mode("balanced")

    monkeypatch.setattr("src.observer.manager.log_background_task_event", end_focus)
    await _meeting_ends()
    assert len(sent) == 1 and await insight_queue.count() == 0


@pytest.mark.asyncio
async def test_focus_that_starts_while_a_bundle_is_prepared_holds_it(async_db, sent, monkeypatch):
    await insight_queue.enqueue("Review the launch notes.")
    read = insight_queue.peek_all

    async def read_then_focus(**kwargs):
        rows = await read(**kwargs)
        context_manager.update_interruption_mode("focus")
        return rows

    monkeypatch.setattr(insight_queue, "peek_all", read_then_focus)
    await _meeting_ends()
    assert sent == [] and await insight_queue.count() == 1


@pytest.mark.asyncio
async def test_two_deliveries_at_once_send_a_message_once(async_db, sent, monkeypatch):
    rows = {"one": SimpleNamespace(id="one", content="Review the launch notes.", intervention_id=None)}
    reading, go = asyncio.Event(), asyncio.Event()

    async def peek_all(**_kwargs):
        found = list(rows.values())
        reading.set()
        await go.wait()
        return found

    async def delete_many(ids):
        return len([rows.pop(item) for item in ids if item in rows])

    monkeypatch.setattr(insight_queue, "peek_all", peek_all)
    monkeypatch.setattr(insight_queue, "delete_many", delete_many)
    # Both have taken their first step before this test continues, so without a lock both hold the row.
    deliveries = [asyncio.create_task(context_manager._deliver_bundle(0)) for _ in range(2)]
    await reading.wait()
    go.set()
    await asyncio.gather(*deliveries)
    assert len(sent) == 1 and rows == {}


@pytest.mark.asyncio
async def test_a_message_does_not_expire_while_focus_holds_it(client, async_db, sent):
    await _set_mode(client, "focus")
    await _age_queue(async_db, 60)
    assert await insight_queue.count() == 1
    assert len(await insight_queue.peek()) == len(await insight_queue.peek_all()) == 1
    # Focus ends in a meeting and the cockpit reads the queue before the meeting is over.
    context_manager._context.user_state = "in_meeting"
    await _set_mode(client, "balanced")
    assert len(await insight_queue.peek_all()) == 1
    await _meeting_ends()
    assert len(sent) == 1 and "Old note" in sent[0]


@pytest.mark.asyncio
async def test_more_messages_than_one_read_shows_all_go_out(client, async_db, sent):
    await _set_mode(client, "focus")
    async with async_db() as db:
        db.add_all([QueuedInsight(content=f"Note {index}.") for index in range(130)])
    await _set_mode(client, "balanced")
    assert sum(text.count("- Note") for text in sent) == 130 and await insight_queue.count() == 0


@pytest.mark.asyncio
async def test_focus_that_starts_between_two_notifications_holds_the_rest(async_db, monkeypatch):
    from src.observer import delivery

    await insight_queue.enqueue("First owner.", owner_principal_id="a", operator_session_id="root-a", urgency=4)
    monkeypatch.setattr(delivery, "_active_channel_adapters", lambda: {"native_notification"})
    await insight_queue.enqueue("Second owner.", owner_principal_id="b", operator_session_id="root-b", urgency=2)
    context_manager.update_screen_context("Terminal", None)  # the daemon is connected
    enqueue = delivery.native_notification_queue.enqueue
    bodies = []

    async def enqueue_then_focus(**kwargs):
        bodies.append(kwargs["body"])
        notification = await enqueue(**kwargs)
        context_manager.update_interruption_mode("focus")
        return notification

    with patch.object(delivery.native_notification_queue, "enqueue", enqueue_then_focus):
        assert await delivery.deliver_queued_bundle() == 1
    assert len(bodies) == 1 and "First owner." in bodies[0]
    assert [item.content for item in await insight_queue.peek_all()] == ["Second owner."]


def _connect(connected):
    from src.scheduler import connection_manager

    connection_manager.ws_manager.active_count = int(connected)
    connection_manager.ws_manager.connects += int(connected)


async def _refresh():
    await context_manager.refresh()
    await drain_tracked_tasks()


@pytest.mark.asyncio
async def test_focus_that_ends_in_the_evening_sends_the_next_morning(client, async_db, sent, monkeypatch):
    day = {"time_of_day": "evening", "day_of_week": "Monday", "is_working_hours": False}
    monkeypatch.setattr("src.observer.sources.time_source.gather_time", lambda: day)
    await insight_queue.enqueue("Review the launch notes.")
    await _set_mode(client, "focus")
    await _refresh()
    assert context_manager.get_context().user_state == "winding_down"
    await _set_mode(client, "balanced")
    await _refresh()
    assert sent == []
    day["time_of_day"] = "morning"
    await _refresh()
    await _refresh()
    assert len(sent) == 1 and await insight_queue.count() == 0


@pytest.mark.asyncio
async def test_focus_that_ends_with_nothing_connected_sends_once_something_is(client, async_db, sent):
    await insight_queue.enqueue("Review the launch notes.")
    await _set_mode(client, "focus")
    _connect(False)
    await _set_mode(client, "balanced")
    await _refresh()
    assert sent == [] and await insight_queue.count() == 1
    _connect(True)
    await _refresh()
    assert len(sent) == 1 and await insight_queue.count() == 0


@pytest.mark.asyncio
async def test_focus_that_ends_while_the_observer_is_blocked_sends_once_it_is_active(client, async_db, sent):
    await insight_queue.enqueue("Review the launch notes.")
    await _set_mode(client, "focus")
    block = SimpleNamespace(reason="cordis_boot_proof_missing")
    with patch("src.runtime_plugins.adapters.adapter_gate.check", return_value=block):
        await _set_mode(client, "balanced")
        assert sent == []
    await _refresh()
    assert len(sent) == 1 and await insight_queue.count() == 0


@pytest.mark.asyncio
async def test_messages_left_from_the_last_run_go_out_after_a_restart(async_db, sent):
    from src.db.models import UserProfile

    await insight_queue.enqueue("Review the launch notes.")
    context_manager.use_saved_modes(UserProfile(id="singleton"))
    await _refresh()
    assert len(sent) == 1 and await insight_queue.count() == 0


@pytest.mark.asyncio
async def test_a_release_that_fails_is_tried_again_only_when_a_transport_changes(client, async_db, sent, monkeypatch):
    await insight_queue.enqueue("Review the launch notes.")
    tries = AsyncMock(return_value=0)
    monkeypatch.setattr("src.observer.delivery.deliver_queued_bundle", tries)
    await _set_mode(client, "focus")
    await _set_mode(client, "balanced")
    await _refresh()
    await _refresh()
    assert tries.await_count == 1
    context_manager.update_screen_context("Safari", None)  # the daemon connects
    await _refresh()
    await _refresh()
    assert tries.await_count == 2
    _connect(True)  # the cockpit reconnected between two refreshes
    await _refresh()
    await _refresh()
    assert tries.await_count == 3
    tries.side_effect = RuntimeError("database is locked")
    _connect(True)
    await _refresh()
    tries.side_effect = None
    await _refresh()
    await _refresh()
    assert tries.await_count == 5  # the failed one, and one more after it


@pytest.mark.asyncio
async def test_a_message_queued_just_after_focus_ended_goes_out(async_db, sent, monkeypatch):
    from src.models.schemas import WSResponse
    from src.observer.delivery import deliver_or_queue

    context_manager.update_interruption_mode("focus")
    enqueue = insight_queue.enqueue

    async def focus_ends_first(**kwargs):
        # The delivery for the end of focus finds the queue still empty.
        context_manager.update_interruption_mode("balanced")
        await drain_tracked_tasks()
        assert sent == []
        return await enqueue(**kwargs)

    monkeypatch.setattr(insight_queue, "enqueue", focus_ends_first)
    decision = await deliver_or_queue(WSResponse(
        type="proactive", content="Review the launch notes.", intervention_type="advisory", urgency=2))
    await drain_tracked_tasks()
    assert decision.reason == "focus_mode"
    assert len(sent) == 1 and await insight_queue.count() == 0


@pytest.mark.asyncio
async def test_restarting_the_expiry_keeps_the_order_and_messages_still_expire(client, async_db, sent):
    now = datetime.now(timezone.utc)
    await _set_mode(client, "focus")
    async with async_db() as db:
        db.add_all([QueuedInsight(content=f"Note {index}.", created_at=now - timedelta(hours=40 - index))
                    for index in range(5)])
    before = [item.content for item in await insight_queue.peek_all()]
    context_manager._context.user_state = "in_meeting"
    queued_at = [item.created_at for item in await insight_queue.peek_all()]
    for mode in ("balanced", "focus", "balanced"):
        await _set_mode(client, mode)
        rows = await insight_queue.peek_all()
        assert [item.content for item in rows] == before == [f"Note {index}." for index in range(5)]
        assert [item.created_at for item in rows] == queued_at  # what the operator sees stays true
    # Focus is off and the meeting, which also pauses the expiry, is over: a day later they expire as usual.
    context_manager._context.user_state = "available"
    async with async_db() as db:
        await db.execute(update(QueuedInsight).values(expiry_from=now - timedelta(hours=25)))
    assert await insight_queue.peek_all() == [] and sent == []


@pytest.mark.asyncio
async def test_focus_does_not_revive_what_had_already_expired(client, async_db, sent):
    await _age_queue(async_db, 25)
    await _set_mode(client, "focus")
    await _set_mode(client, "balanced")
    assert sent == []
    async with async_db() as db:
        assert (await db.execute(select(QueuedInsight))).scalars().all() == []


@pytest.mark.asyncio
async def test_many_long_messages_of_one_session_fit_the_native_queue(client, async_db, sent, monkeypatch):
    from src.db.models import NativeNotificationOutbox, Session

    async with async_db() as db:
        db.add(Session(id="session-1", owner_principal_id="operator"))
        await db.flush()
        db.add_all([QueuedInsight(content=f"Note {index:03d} " + "x" * 150, session_id="session-1",
                                  owner_principal_id="operator", operator_session_id="root")
                    for index in range(120)])
    _native(monkeypatch)
    await _set_mode(client, "focus")
    await _set_mode(client, "balanced")
    assert await insight_queue.count() == 0
    async with async_db() as db:
        bodies = [row.body for row in (await db.execute(select(NativeNotificationOutbox))).scalars()]
    text = "".join(bodies)
    assert len(bodies) > 1 and all(text.count(f"Note {index:03d} ") == 1 for index in range(120))


@pytest.mark.asyncio
async def test_a_message_the_browser_may_not_get_does_not_hold_back_the_others(client, async_db, sent):
    async with async_db() as db:
        db.add(QueuedInsight(content="Private note.", owner_principal_id="operator", operator_session_id="root", urgency=4))
    await insight_queue.enqueue("Review the launch notes.")
    await _set_mode(client, "focus")
    await _set_mode(client, "balanced")
    assert len(sent) == 1 and "Review the launch notes." in sent[0] and "Private" not in sent[0]
    assert [item.content for item in await insight_queue.peek_all()] == ["Private note."]


@pytest.mark.asyncio
async def test_with_cockpit_and_daemon_every_message_goes_out_once(client, async_db, sent, monkeypatch):
    from src.db.models import NativeNotificationOutbox
    from src.observer import delivery

    monkeypatch.setattr(delivery, "_active_channel_adapters", lambda: {"websocket", "native_notification"})
    context_manager.update_screen_context("Safari", None)
    async with async_db() as db:
        for login in ("root-1", "root-2"):
            db.add(QueuedInsight(content=f"Private {login}.", owner_principal_id="operator", operator_session_id=login))
    await insight_queue.enqueue("Review the launch notes.")
    await _set_mode(client, "focus")
    await _set_mode(client, "balanced")
    assert await insight_queue.count() == 0
    async with async_db() as db:
        text = "".join(sent + [row.body for row in (await db.execute(select(NativeNotificationOutbox))).scalars()])
    for content in ("Private root-1.", "Private root-2.", "Review the launch notes."):
        assert text.count(content) == 1, content
    assert "Private" not in "".join(sent)


@pytest.mark.asyncio
async def test_a_failed_delete_after_the_broadcast_never_sends_again(client, async_db, sent, monkeypatch):
    await insight_queue.enqueue("Review the launch notes.")
    delete_many = insight_queue.delete_many
    failing = AsyncMock(side_effect=RuntimeError("database is locked"))
    monkeypatch.setattr(insight_queue, "delete_many", failing)
    await _set_mode(client, "focus")
    await _set_mode(client, "balanced")
    await _refresh()
    assert len(sent) == 1 and failing.await_count == 2 and await insight_queue.count() == 1
    monkeypatch.setattr(insight_queue, "delete_many", delete_many)
    await _refresh()
    assert len(sent) == 1 and await insight_queue.count() == 0

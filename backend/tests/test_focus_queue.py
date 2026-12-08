"""Queued messages and focus mode: held while focus is on, sent exactly once after it ends."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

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
        broadcast=broadcast, active_count=1))
    monkeypatch.setattr("src.observer.delivery._active_channel_adapters", lambda: {"websocket"})
    monkeypatch.setattr("src.observer.sources.time_source.gather_time", lambda: {
        "time_of_day": "morning", "day_of_week": "Monday", "is_working_hours": True})
    monkeypatch.setattr("src.observer.sources.calendar_source.gather_calendar", AsyncMock(return_value={
        "upcoming_events": [], "current_event": None}))
    return texts


async def _meeting_ends():
    context_manager._context.user_state = "in_meeting"
    await context_manager.refresh()
    assert context_manager.get_context().user_state in {"available", "transitioning"}
    await drain_tracked_tasks()


async def _set_mode(client, mode):
    assert (await client.put("/api/settings/interruption-mode", json={"mode": mode})).status_code == 200
    await drain_tracked_tasks()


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

    async def read_then_focus():
        rows = await read()
        context_manager.update_interruption_mode("focus")
        return rows

    monkeypatch.setattr(insight_queue, "peek_all", read_then_focus)
    await _meeting_ends()
    assert sent == [] and await insight_queue.count() == 1


@pytest.mark.asyncio
async def test_two_deliveries_at_once_send_a_message_once(async_db, sent, monkeypatch):
    rows = {"one": SimpleNamespace(id="one", content="Review the launch notes.", intervention_id=None)}
    reading, go = asyncio.Event(), asyncio.Event()

    async def peek_all():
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
async def test_more_messages_than_one_bundle_holds_all_go_out(client, async_db, sent):
    await _set_mode(client, "focus")
    async with async_db() as db:
        db.add_all([QueuedInsight(content=f"Note {index}.") for index in range(130)])
    await _set_mode(client, "balanced")
    assert len(sent) == 2 and await insight_queue.count() == 0


@pytest.mark.asyncio
async def test_focus_that_starts_between_two_notifications_holds_the_rest(async_db, monkeypatch):
    from src.observer import delivery

    await insight_queue.enqueue("First owner.", owner_principal_id="a", operator_session_id="root-a", urgency=4)
    monkeypatch.setattr(delivery, "_active_channel_adapters", lambda: {"native_notification"})
    monkeypatch.setattr(delivery, "_group_native_bundle_items", lambda items: [[item] for item in items])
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

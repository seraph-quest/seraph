import copy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch, MagicMock

from gcsa._services.events_service import EventsService
import pytest

from config.settings import settings
from src.audit.repository import audit_repository
from src.observer import manager as manager_module
from src.observer.manager import ContextManager
from src.observer.sources.calendar_source import gather_calendar
from src.scheduler.jobs.calendar_scan import run_calendar_scan
from tests.support.clock import use_fake_clock


class TestCalendarSource:
    @pytest.mark.asyncio
    async def test_no_credentials_returns_empty(self, async_db):
        mock_path = MagicMock()
        mock_path.exists.return_value = False
        with patch("src.observer.sources.calendar_source._CREDENTIALS_PATH", mock_path):
            result = await gather_calendar()

        assert result["upcoming_events"] == []
        assert result["current_event"] is None
        events = await audit_repository.list_events(limit=5)
        assert any(
            event["event_type"] == "integration_unavailable"
            and event["tool_name"] == "observer_source:calendar"
            and event["details"]["reason"] == "missing_credentials"
            for event in events
        )

    @pytest.mark.asyncio
    async def test_with_events(self, async_db):
        mock_path = MagicMock()
        mock_path.exists.return_value = True

        with patch("src.observer.sources.calendar_source._CREDENTIALS_PATH", mock_path), \
             patch("src.observer.sources.calendar_source._fetch_events") as mock_fetch:
            mock_fetch.return_value = {
                "upcoming_events": [
                    {"summary": "Team Standup", "start": "2025-06-02 10:00:00", "end": "2025-06-02 10:30:00"}
                ],
                "current_event": None,
            }
            result = await gather_calendar()

        assert len(result["upcoming_events"]) == 1
        assert result["upcoming_events"][0]["summary"] == "Team Standup"
        events = await audit_repository.list_events(limit=5)
        assert any(
            event["event_type"] == "integration_succeeded"
            and event["tool_name"] == "observer_source:calendar"
            and event["details"]["upcoming_event_count"] == 1
            for event in events
        )

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, async_db):
        mock_path = MagicMock()
        mock_path.exists.return_value = True

        with patch("src.observer.sources.calendar_source._CREDENTIALS_PATH", mock_path), \
             patch("src.observer.sources.calendar_source._fetch_events", side_effect=RuntimeError("fail")):
            result = await gather_calendar()

        assert result["upcoming_events"] == []
        assert result["current_event"] is None
        # Not an empty calendar: the context refresh reports ``source_degraded:calendar``.
        assert (result["observer_source_status"], result["observer_source_reason"]) == (
            "degraded", "calendar_fetch_failed")
        events = await audit_repository.list_events(limit=5)
        assert any(
            event["event_type"] == "integration_failed"
            and event["tool_name"] == "observer_source:calendar"
            and event["details"]["error"] == "fail"
            for event in events
        )

    @pytest.mark.asyncio
    async def test_empty_calendar_logs_empty_result(self, async_db):
        mock_path = MagicMock()
        mock_path.exists.return_value = True

        with patch("src.observer.sources.calendar_source._CREDENTIALS_PATH", mock_path), \
             patch("src.observer.sources.calendar_source._fetch_events", return_value={
                 "upcoming_events": [],
                 "current_event": None,
             }):
            result = await gather_calendar()

        assert result["upcoming_events"] == []
        assert result["current_event"] is None
        events = await audit_repository.list_events(limit=5)
        assert any(
            event["event_type"] == "integration_empty_result"
            and event["tool_name"] == "observer_source:calendar"
            and event["details"]["upcoming_event_count"] == 0
            for event in events
        )


NOW = datetime(2026, 3, 10, 14, 0, tzinfo=timezone.utc)


def _timed(summary, start, end):
    return {"id": summary, "summary": summary, "start": {"dateTime": start}, "end": {"dateTime": end}}


SOON = _timed("Standup", "2026-03-10T10:10:00-04:00", "2026-03-10T10:30:00-04:00")
STARTED = _timed("Review", "2026-03-10T09:30:00-04:00", "2026-03-10T10:30:00-04:00")
ALL_DAY = {"id": "day", "summary": "Offsite", "start": {"date": "2026-03-10"}, "end": {"date": "2026-03-11"}}


@pytest.fixture
def google(monkeypatch, tmp_path):
    """gcsa's own listing and parsing over Google API items; only the HTTP service is fake."""
    credentials = tmp_path / "credentials.json"
    credentials.write_text("{}")
    monkeypatch.setattr("src.observer.sources.calendar_source._CREDENTIALS_PATH", credentials)
    service = MagicMock()
    service.items = []
    service.events.return_value.list.return_value.execute.side_effect = (
        lambda: {"items": copy.deepcopy(service.items)})

    class Calendar(EventsService):
        def __init__(self, **_kwargs):
            self.default_calendar, self.service = "primary", service
    monkeypatch.setattr("gcsa.google_calendar.GoogleCalendar", Calendar)
    with use_fake_clock(start=NOW.timestamp()):
        yield service


@pytest.mark.asyncio
@pytest.mark.parametrize("items, current", [
    pytest.param([SOON], None, id="offset_aware"),
    pytest.param([ALL_DAY], None, id="all_day"),
    pytest.param([STARTED], "Review", id="already_started"),
    pytest.param([ALL_DAY, STARTED, SOON], "Review", id="mixed"),
])
async def test_real_google_events_reach_the_context(async_db, google, items, current):
    google.items = items
    result = await gather_calendar()
    assert [event["summary"] for event in result["upcoming_events"]] == [item["summary"] for item in items]
    assert result["current_event"] == current
    assert "observer_source_status" not in result
    request = google.events.return_value.list.call_args.kwargs
    assert (request["orderBy"], request["singleEvents"]) == ("startTime", True)
    assert datetime.fromisoformat(request["timeMin"]) == NOW
    assert datetime.fromisoformat(request["timeMax"]) == NOW + timedelta(hours=24)


async def _scan(monkeypatch):
    """One ``calendar_scan`` over a context refreshed from the real calendar source."""
    async def calendar():
        return await gather_calendar()
    monkeypatch.setattr(manager_module, "_active_observer_definitions", lambda: [("calendar", "calendar")])
    monkeypatch.setattr(manager_module, "_OBSERVER_SOURCE_RUNNERS", {"calendar": calendar})
    manager = ContextManager()
    monkeypatch.setattr(manager_module, "context_manager", manager)
    deliver = AsyncMock()
    monkeypatch.setattr("src.observer.delivery.deliver_or_queue", deliver)
    await run_calendar_scan()
    events = await audit_repository.list_events(limit=20)
    return manager._context, [call.args[0].content for call in deliver.await_args_list], [
        event["details"].get("reason") for event in events if event["tool_name"] == "calendar_scan"]


@pytest.mark.asyncio
async def test_the_scan_alerts_for_a_real_google_event(async_db, google, monkeypatch):
    google.items = [ALL_DAY, SOON]
    context, alerts, _reasons = await _scan(monkeypatch)
    assert context.salience_reason == "upcoming_event"
    assert len(alerts) == 1 and "Standup" in alerts[0] and "Offsite" not in alerts[0]


@pytest.mark.asyncio
async def test_a_failed_fetch_is_degraded_not_an_empty_calendar(async_db, google, monkeypatch):
    google.events.return_value.list.return_value.execute.side_effect = RuntimeError("unreachable")
    context, alerts, reasons = await _scan(monkeypatch)
    assert context.data_quality == "degraded" and "source_degraded:calendar" in context.data_quality_reason
    assert alerts == [] and reasons == ["calendar_unavailable"]


@pytest.mark.asyncio
@pytest.mark.parametrize("start, alerted, salient", [
    ("2026-03-10T10:15:00", True, True),  # 15 minutes out in the operator's zone
    ("2026-03-10T10:15:01", False, True),
    ("2026-03-10T11:00:00", False, True),  # 60 minutes out
    ("2026-03-10T11:00:01", False, False),
    ("2026-03-10T14:10:00", False, False),  # 10 minutes out only if read as UTC
    ("2026-03-10T10:15:00-04:00", True, True),
    ("2026-03-10T14:15:00Z", True, True),
])
async def test_salience_and_the_scan_read_a_start_time_the_same_way(
        async_db, google, monkeypatch, start, alerted, salient):
    monkeypatch.setattr(settings, "user_timezone", "America/New_York")
    monkeypatch.setattr("src.observer.sources.calendar_source._fetch_events", lambda: {
        "upcoming_events": [{"summary": "Standup", "start": start}], "current_event": None})
    context, alerts, _reasons = await _scan(monkeypatch)
    assert (bool(alerts), context.salience_reason == "upcoming_event") == (alerted, salient)


@pytest.mark.asyncio
async def test_an_all_day_event_is_never_about_to_start(async_db, google, monkeypatch):
    """Ten minutes before its date begins, tomorrow's all-day event is listed but alerts nobody."""
    google.items = [{**ALL_DAY, "start": {"date": "2026-03-11"}, "end": {"date": "2026-03-12"}}]
    with use_fake_clock(start=datetime(2026, 3, 10, 23, 50, tzinfo=timezone.utc).timestamp()):
        context, alerts, _reasons = await _scan(monkeypatch)
    assert [event["summary"] for event in context.upcoming_events] == ["Offsite"]
    assert alerts == [] and context.salience_reason != "upcoming_event"


@pytest.mark.asyncio
async def test_all_day_and_started_events_do_not_hide_the_next_meeting(async_db, google, monkeypatch):
    """Google lists them first; the meeting in progress and the next one still count."""
    days = [{**ALL_DAY, "id": f"day-{n}", "summary": f"Offsite {n}"} for n in range(3)]
    google.items = [*days, STARTED, SOON]
    context, alerts, _reasons = await _scan(monkeypatch)
    assert context.current_event == "Review"
    assert [event["summary"] for event in context.upcoming_events] == ["Offsite 0", "Review", "Standup"]
    assert len(alerts) == 1 and "Standup" in alerts[0]


@pytest.mark.asyncio
async def test_no_google_calendar_set_up_is_good_not_degraded(async_db, google, monkeypatch, tmp_path):
    monkeypatch.setattr("src.observer.sources.calendar_source._CREDENTIALS_PATH", tmp_path / "absent.json")
    context, alerts, reasons = await _scan(monkeypatch)
    assert (context.data_quality, context.data_quality_reason, context.observer_confidence) == ("good", None, "grounded")
    assert not context.calendar_unavailable and not context.only_calendar_unavailable
    assert alerts == [] and reasons == ["no_upcoming_events"]
    google.events.assert_not_called()

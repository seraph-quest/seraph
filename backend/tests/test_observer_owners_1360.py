"""#1360: the observer-owned runtime owners that #1209 owned but did not gate.

``ContextManager.refresh`` and the calendar context source ``gather_calendar``
run only while ``seraph.observer.v1`` is active; otherwise they gather nothing
and record a visible block on the #1025 job status, which the next admitted run
clears. The calendar source also contacts Google only while the
``seraph.calendar.v1`` seam admits it. The screen retention job deletes data
that already exists, so it runs whatever the domain's state, and the lifespan's
mode-loading steps restore the operator's policy, so they are never skipped.

No provider is contacted (the Google fetch is replaced), no daemon or Cordis
child is started, and nothing waits on time.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import inspect

import pytest
from sqlalchemy import select, update

from src.db.models import RuntimeCompositionState, ScreenObservation
from src.observer import manager as manager_module
from src.observer.manager import ContextManager
from src.observer.sources import calendar_source
from src.runtime_plugins.adapters import (CALENDAR_CONTEXT_STATUS_KEY, CONTEXT_REFRESH_STATUS_KEY, AdapterGate,
                                          adapter_gate)
from src.runtime_plugins.ownership import OBSERVER_DOMAIN, legacy_composition_digest
from src.scheduler import job_status

pytestmark = pytest.mark.usefixtures("db")

_DIGEST = "d" * 64


async def _seed():
    from src.db.engine import init_db
    await init_db()


async def _set_observer_row(**values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == OBSERVER_DOMAIN).values(**values))


async def _attach_lost_cordis_child():
    """The observer is Cordis-owned and its child stops admitting: a fault (``cordis_boot_proof_missing``)."""
    from tests.test_cordis_services_core import _boot_host
    await _seed()
    await _set_observer_row(owner_kind="cordis", epoch=2, composition_digest=_DIGEST)
    host = _boot_host({OBSERVER_DOMAIN: _DIGEST})
    await adapter_gate.attach(host, bundles=None, audit=False)
    assert adapter_gate.check(OBSERVER_DOMAIN) is None
    host.state = "blocked"
    assert adapter_gate.check(OBSERVER_DOMAIN).reason == "cordis_boot_proof_missing"
    return host


async def _roll_observer_back_to_legacy():
    await _set_observer_row(owner_kind="legacy", epoch=3, composition_digest=legacy_composition_digest(OBSERVER_DOMAIN))
    await adapter_gate.refresh()
    assert adapter_gate.check(OBSERVER_DOMAIN) is None


def _counting_sources(monkeypatch):
    """Replace every observer source with a counting stand-in; return the call log."""
    calls: list[str] = []

    def runner(name, payload):
        async def run(**_kwargs):
            calls.append(name)
            return dict(payload)
        return run

    monkeypatch.setattr(manager_module, "_active_observer_definitions",
                        lambda: [("time", "time"), ("calendar", "calendar")])
    monkeypatch.setattr(manager_module, "_OBSERVER_SOURCE_RUNNERS", {
        "time": runner("time", {"time_of_day": "morning", "day_of_week": "Monday", "is_working_hours": True}),
        "calendar": runner("calendar", {"upcoming_events": [{"summary": "Standup"}], "current_event": None}),
    })
    return calls


def _recorded_events(monkeypatch):
    events: list[dict] = []

    async def record(**kwargs):
        events.append(kwargs)
    from src.audit import runtime as audit_runtime
    monkeypatch.setattr(audit_runtime, "log_scheduler_job_event", record)
    return events


def _assert_neutralised(ctx, reason):
    assert (ctx.data_quality, ctx.data_quality_reason) == ("stale", f"observer_inactive:{reason}")
    assert (ctx.time_of_day, ctx.day_of_week, ctx.is_working_hours) == ("unknown", "unknown", False)
    assert (ctx.upcoming_events, ctx.current_event, ctx.recent_git_activity) == ([], None, None)
    assert (ctx.active_project, ctx.active_window, ctx.screen_context) == (None, None, None)
    assert ctx.observer_confidence == "degraded"  # the lowest
    assert ctx.salience_reason != "upcoming_event" and ctx.salience_reason != "current_event"
    block = ctx.to_prompt_block()
    assert "Upcoming events" not in block and "Standup" not in block
    assert f"Observer: inactive ({reason})" in block


async def _admitted_context_with_a_soon_event(monkeypatch):
    """One admitted refresh holding an event 10 minutes out, then the observer's Cordis child is lost."""
    # With an offset, as Google sends it.
    soon = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    calls: list[str] = []

    async def calendar(**_kwargs):
        calls.append("calendar")
        return {"upcoming_events": [{"summary": "Standup", "start": soon}], "current_event": None}

    async def time(**_kwargs):
        calls.append("time")
        return {"time_of_day": "morning", "day_of_week": "Monday", "is_working_hours": True}
    monkeypatch.setattr(manager_module, "_active_observer_definitions",
                        lambda: [("time", "time"), ("calendar", "calendar")])
    monkeypatch.setattr(manager_module, "_OBSERVER_SOURCE_RUNNERS", {"time": time, "calendar": calendar})
    mgr = ContextManager()
    mgr.update_approval_mode("always")
    mgr.update_tool_policy_mode("safe")
    admitted = await mgr.refresh()  # the gate is not attached yet: admitted
    assert admitted.upcoming_events and admitted.salience_reason == "upcoming_event"
    monkeypatch.setattr(manager_module, "context_manager", mgr)
    await _attach_lost_cordis_child()
    return mgr, calls


# ------------------------------------------------------------------ ContextManager.refresh

@pytest.mark.asyncio
async def test_an_unattached_gate_refreshes_as_before_and_records_nothing(monkeypatch):
    calls = _counting_sources(monkeypatch)
    assert adapter_gate.attached is False and adapter_gate.pending is False
    ctx = await ContextManager().refresh()
    assert calls == ["time", "calendar"]
    assert (ctx.time_of_day, ctx.data_quality) == ("morning", "good")
    assert await job_status.status_row(CONTEXT_REFRESH_STATUS_KEY) is None


@pytest.mark.asyncio
async def test_a_blocked_observer_skips_the_refresh_visibly_and_the_next_admitted_run_clears_it(monkeypatch):
    calls = _counting_sources(monkeypatch)
    events = _recorded_events(monkeypatch)
    await _seed()
    from src.runtime_plugins.bridge import cordis_host
    await adapter_gate.attach(cordis_host, bundles=None, audit=False)
    mgr = ContextManager()
    first = await mgr.refresh()
    assert calls == ["time", "calendar"] and first.upcoming_events == [{"summary": "Standup"}]
    # Nothing was blocked, so an admitted refresh writes no status row.
    assert await job_status.status_row(CONTEXT_REFRESH_STATUS_KEY) is None

    await _attach_lost_cordis_child()
    for _ in range(3):
        skipped = await mgr.refresh()
    # No source ran, and it fails closed: the returned and the stored snapshot both drop every
    # observation-derived field (review B1 on #1394), so no later get_context() read claims "good".
    assert calls == ["time", "calendar"]
    for ctx in (skipped, mgr.get_context()):
        _assert_neutralised(ctx, "cordis_boot_proof_missing")
    row = await job_status.status_row(CONTEXT_REFRESH_STATUS_KEY)
    assert (row["state"], row["reason"], row["source"]) == ("blocked", "cordis_boot_proof_missing", "adapter")
    assert f"/api/runtime/composition/domains/{OBSERVER_DOMAIN}/owner" in row["recovery"]
    # One Activity entry for the transition into blocked, not one per refresh.
    assert [(item["job_name"], item["outcome"], item["details"]["reason"]) for item in events] == [
        (CONTEXT_REFRESH_STATUS_KEY, "blocked", "cordis_boot_proof_missing")]

    await _roll_observer_back_to_legacy()
    refreshed = await mgr.refresh()
    assert calls == ["time", "calendar"] * 2 and refreshed.data_quality == "good"
    # The admitted refresh restores normal data, in what it returns and in what it stores.
    for ctx in (refreshed, mgr.get_context()):
        assert (ctx.time_of_day, ctx.upcoming_events, ctx.observer_confidence) == (
            "morning", [{"summary": "Standup"}], "grounded")
        assert "Observer: inactive" not in ctx.to_prompt_block()
    row = await job_status.status_row(CONTEXT_REFRESH_STATUS_KEY)
    assert (row["state"], row["reason"], row["recovery"]) == ("ok", "", None)
    assert len(events) == 1


@pytest.mark.asyncio
async def test_a_scoped_refresh_never_returns_another_scopes_goals_while_blocked(monkeypatch):
    _counting_sources(monkeypatch)
    await _attach_lost_cordis_child()
    mgr = ContextManager()
    mgr._context = mgr._context.__class__(active_goals_summary="unscoped goals")
    ctx = await mgr.refresh(owner_principal_id="principal", owner_session_id="session")
    assert ctx.active_goals_summary == ""
    assert (ctx.data_quality, ctx.data_quality_reason) == ("stale", "observer_inactive:cordis_boot_proof_missing")


@pytest.mark.asyncio
async def test_calendar_scan_sends_no_alert_from_a_stale_snapshot_while_the_observer_is_blocked(monkeypatch):
    mgr, calls = await _admitted_context_with_a_soon_event(monkeypatch)
    delivered: list[str] = []

    async def deliver(message, **_kwargs):
        delivered.append(message.content)
    import src.observer.delivery as delivery
    monkeypatch.setattr(delivery, "deliver_or_queue", deliver)
    from src.scheduler.jobs import calendar_scan
    events: list[dict] = []

    async def record(**kwargs):
        events.append(kwargs)
    monkeypatch.setattr(calendar_scan, "log_scheduler_job_event", record)
    await calendar_scan.run_calendar_scan()
    assert calls == ["time", "calendar"]  # only the admitted refresh gathered
    assert delivered == []
    assert [(item["outcome"], item["details"]["reason"], item["details"]["observer_reason"]) for item in events] == [
        ("skipped", "observer_inactive", "cordis_boot_proof_missing")]
    # What delivery and every other reader see afterwards is neutralised too.
    _assert_neutralised(mgr.get_context(), "cordis_boot_proof_missing")

    # Admitted again: the scan sees the live event and alerts.
    await _roll_observer_back_to_legacy()
    await calendar_scan.run_calendar_scan()
    assert calls == ["time", "calendar"] * 2
    assert len(delivered) == 1 and "Standup" in delivered[0]


@pytest.mark.asyncio
@pytest.mark.usefixtures("mocked_canonical_inference_context")
async def test_briefing_and_guardian_inputs_carry_no_stale_observations_while_blocked(monkeypatch):
    mgr, _calls = await _admitted_context_with_a_soon_event(monkeypatch)
    # The daily briefing's prompt: captured at the inference boundary, which then times out (no call made).
    from src.scheduler.jobs import daily_briefing
    from src.memory.hybrid_retrieval import HybridMemoryRetrievalResult
    prompts: list[str] = []

    def guardian_completion_fn(_name, _fn):
        async def complete(*, messages, **_kwargs):
            prompts.append(messages[0]["content"])
            raise asyncio.TimeoutError
        return complete

    async def no_memories(*_args, **_kwargs):
        return HybridMemoryRetrievalResult(context="", buckets={}, degraded=False, hits=(), diagnostics=())

    async def ignore(**_kwargs):
        return None
    monkeypatch.setattr(daily_briefing, "guardian_completion_fn", guardian_completion_fn)
    monkeypatch.setattr(daily_briefing, "retrieve_hybrid_memory", no_memories)
    monkeypatch.setattr(daily_briefing, "log_scheduler_job_event", ignore)
    monkeypatch.setattr("src.memory.soul.read_soul", lambda: "# Soul")
    await daily_briefing.run_daily_briefing()
    assert len(prompts) == 1
    assert "Standup" not in prompts[0] and "No events scheduled." not in prompts[0]
    assert "Calendar unavailable" in prompts[0]
    assert "Observer: inactive (cordis_boot_proof_missing)" in prompts[0]
    assert "Time: unknown (unknown)" in prompts[0]

    # The guardian state's observer input, refreshed (scoped) and read (unscoped and scoped).
    scope = {"owner_principal_id": "principal", "owner_session_id": "session"}
    for ctx in (await mgr.refresh(**scope), mgr.get_context(**scope), mgr.get_context(),
                await mgr.refresh(service_id="guardian")):
        assert (ctx.data_quality, ctx.upcoming_events, ctx.current_event, ctx.time_of_day) == (
            "stale", [], None, "unknown")
        assert ctx.observer_confidence == "degraded" and "Standup" not in ctx.to_prompt_block()
    # Operator policy is never neutralised.
    stored = mgr.get_context()
    assert (stored.approval_mode, stored.tool_policy_mode) == ("always", "safe")


@pytest.mark.asyncio
async def test_an_unblock_records_no_transition_episodes_but_a_real_change_still_does(monkeypatch):
    """Review B2 on #1394: the first admitted refresh after a block compares against the neutral snapshot."""
    from src.db.engine import get_session
    import src.memory.observer_episodes as episodes
    async with get_session() as session:
        session.add(ScreenObservation(id="seraph", app_name="Editor", project="Seraph", duration_s=60))

    async def time(**_kwargs):
        return {"time_of_day": "morning", "day_of_week": "Monday", "is_working_hours": True}
    monkeypatch.setattr(manager_module, "_active_observer_definitions", lambda: [("time", "time")])
    monkeypatch.setattr(manager_module, "_OBSERVER_SOURCE_RUNNERS", {"time": time})
    recorded: list[list[str]] = []
    original = episodes.memory_repository.create_episode_batch

    async def capture(*, items):
        recorded.append([item["summary"] for item in items])
        return await original(items=items)
    monkeypatch.setattr(episodes.memory_repository, "create_episode_batch", capture)
    mgr = ContextManager()
    await mgr.refresh()
    await mgr.refresh()  # steady: the project is already Seraph
    steady = list(recorded)
    assert mgr.get_context().active_project == "Seraph"

    for _ in range(2):  # two block/unblock cycles
        await _attach_lost_cordis_child()
        assert (await mgr.refresh()).active_project is None
        await _roll_observer_back_to_legacy()
        restored = await mgr.refresh()
        assert (restored.active_project, restored.data_quality) == ("Seraph", "good")
    assert recorded == steady  # no episode from either unblock

    # A genuine change between two admitted refreshes is still remembered.
    async with get_session() as session:
        session.add(ScreenObservation(id="other", app_name="Editor", project="Atlas", duration_s=600))
    assert (await mgr.refresh()).active_project == "Atlas"
    assert len(recorded) == len(steady) + 1
    assert "Observer project shifted to Atlas" in recorded[-1]


@pytest.mark.asyncio
async def test_screen_content_posted_after_the_block_stays_out_of_an_owners_blocked_context(monkeypatch):
    """Every scope follows the shared screen content, but not a scope that was neutralised by a block."""
    mgr, _calls = await _admitted_context_with_a_soon_event(monkeypatch)
    scope = {"owner_principal_id": "principal", "owner_session_id": "session"}
    await mgr.refresh(**scope)
    mgr.update_screen_context("Terminal", "After the block")
    mgr.update_approval_mode("high_risk")
    _assert_neutralised(mgr.get_context(**scope), "cordis_boot_proof_missing")
    # Admitted again, but not refreshed yet: still neutral, and the mode is current.
    await _roll_observer_back_to_legacy()
    ctx = mgr.get_context(**scope)
    _assert_neutralised(ctx, "cordis_boot_proof_missing")
    assert ctx.approval_mode == "high_risk"


@pytest.mark.asyncio
async def test_a_read_only_turn_sees_the_neutral_snapshot_before_any_blocked_refresh(monkeypatch):
    """Chat reads ``get_context()`` without refreshing: it never sees pre-block observations."""
    mgr, calls = await _admitted_context_with_a_soon_event(monkeypatch)
    # No refresh has run since the block: the stored snapshot still holds the admitted data ...
    assert mgr._context.upcoming_events and mgr._context.data_quality == "good"
    # ... but every read is neutral, unscoped and scoped, and the read stores nothing.
    for ctx in (mgr.get_context(), mgr.get_context(owner_principal_id="p", owner_session_id="s")):
        _assert_neutralised(ctx, "cordis_boot_proof_missing")
    assert mgr._context.upcoming_events and mgr._scoped_contexts == {}
    assert (mgr.get_context().approval_mode, mgr.get_context().tool_policy_mode) == ("always", "safe")
    assert calls == ["time", "calendar"]
    assert await job_status.status_row(CONTEXT_REFRESH_STATUS_KEY) is None  # a read records nothing
    # Admitted again: reads return the stored live data unchanged.
    await _roll_observer_back_to_legacy()
    assert mgr.get_context() is mgr._context and mgr.get_context().upcoming_events


@pytest.mark.asyncio
async def test_a_profile_without_the_edge_bundle_records_the_refresh_as_disabled_not_blocked(monkeypatch):
    calls = _counting_sources(monkeypatch)
    events = _recorded_events(monkeypatch)
    await _seed()
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.profiles import PROFILES
    await adapter_gate.attach(cordis_host, bundles=PROFILES["headless"].bundles, audit=False)
    ctx = await ContextManager().refresh()
    assert calls == [] and ctx.data_quality_reason == "observer_inactive:adapter_bundle_not_selected"
    row = await job_status.status_row(CONTEXT_REFRESH_STATUS_KEY)
    assert (row["state"], row["reason"], row["source"]) == ("disabled", "adapter_bundle_not_selected", "adapter")
    assert events == []  # a choice is visible, never announced as a fault


@pytest.mark.asyncio
async def test_the_boot_window_refuses_the_refresh_and_records_nothing(monkeypatch):
    calls = _counting_sources(monkeypatch)
    gate = AdapterGate()
    monkeypatch.setattr("src.runtime_plugins.adapters.adapter_gate", gate)
    gate.begin()
    ctx = await ContextManager().refresh()
    assert calls == [] and ctx.data_quality_reason == "observer_inactive:adapter_gate_pending"
    assert await job_status.status_row(CONTEXT_REFRESH_STATUS_KEY) is None


def test_the_lifespan_refreshes_the_context_only_after_every_gate_attached_and_always_loads_policy_modes():
    from src.runtime_plugins import application as app_module
    source = inspect.getsource(app_module._full_services)
    refresh = source.index("await context_manager.refresh()")
    assert source.count("await context_manager.refresh()") == 1
    for attach in ("adapter_gate.attach(", "calendar_seam.attach(", "github_seam.attach("):
        assert source.index(attach) < refresh, attach
    assert refresh < source.index("yield")
    # The persisted policy modes are restored unconditionally, before anything can use them.
    approval = source.index("context_manager.use_saved_modes(")
    assert approval < source.index("init_scheduler()")
    # ... or, if they cannot be read, the strictest ones.
    assert approval < source.index("context_manager.use_strictest_modes(") < source.index("init_scheduler()")
    window = source[source.rindex("try:", 0, approval):approval]
    assert "adapter" not in window and "refuse" not in window


# ------------------------------------------------------------------ the calendar context source

def _calendar_fetch(monkeypatch, tmp_path):
    """Present credentials and a replaced Google fetch; return the fetch log."""
    credentials = tmp_path / "google_credentials.json"
    credentials.write_text("{}")
    monkeypatch.setattr(calendar_source, "_CREDENTIALS_PATH", credentials)
    fetched: list[bool] = []

    def fetch():
        fetched.append(True)
        return {"upcoming_events": [{"summary": "Review", "start": "s", "end": "e"}], "current_event": None}
    monkeypatch.setattr(calendar_source, "_fetch_events", fetch)
    return fetched


@pytest.mark.asyncio
async def test_a_blocked_observer_keeps_the_calendar_source_from_contacting_google(monkeypatch, tmp_path):
    fetched = _calendar_fetch(monkeypatch, tmp_path)
    events = _recorded_events(monkeypatch)
    await _attach_lost_cordis_child()
    result = await calendar_source.gather_calendar()
    assert fetched == []
    assert result == {"upcoming_events": [], "current_event": None, "observer_source_status": "degraded",
                      "observer_source_reason": "observer_inactive:cordis_boot_proof_missing",
                      "observer_inactive": True}
    row = await job_status.status_row(CALENDAR_CONTEXT_STATUS_KEY)
    assert (row["state"], row["reason"], row["source"]) == ("blocked", "cordis_boot_proof_missing", "adapter")
    assert [item["job_name"] for item in events] == [CALENDAR_CONTEXT_STATUS_KEY]

    await _roll_observer_back_to_legacy()
    result = await calendar_source.gather_calendar()
    assert fetched == [True] and result["upcoming_events"][0]["summary"] == "Review"
    assert (await job_status.status_row(CALENDAR_CONTEXT_STATUS_KEY))["state"] == "ok"


@pytest.mark.asyncio
async def test_a_closed_calendar_seam_keeps_the_calendar_source_from_contacting_google(monkeypatch, tmp_path):
    fetched = _calendar_fetch(monkeypatch, tmp_path)
    events = _recorded_events(monkeypatch)
    await _seed()
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.calendar_seam import UNAVAILABLE_CODE, calendar_seam
    await adapter_gate.attach(cordis_host, bundles=None, audit=False)
    # A profile without seraph-capabilities: the observer is active, the calendar capability is not.
    await calendar_seam.attach(cordis_host, bundles=("seraph-edge",), audit=False)
    try:
        assert calendar_seam.evaluate() is not None and adapter_gate.check(OBSERVER_DOMAIN) is None
        for _ in range(2):
            result = await calendar_source.gather_calendar()
        assert fetched == []
        assert (result["upcoming_events"], result["observer_source_status"], result["observer_source_reason"]) == (
            [], "degraded", UNAVAILABLE_CODE)
        row = await job_status.status_row(CALENDAR_CONTEXT_STATUS_KEY)
        assert (row["state"], row["reason"], row["source"]) == ("blocked", UNAVAILABLE_CODE, "capability_seam")
        assert row["recovery"]
        assert [(item["job_name"], item["details"]["reason"]) for item in events] == [
            (CALENDAR_CONTEXT_STATUS_KEY, UNAVAILABLE_CODE)]

        # The seam admits Calendar again: the next fetch runs and clears the seam's block.
        await calendar_seam.attach(cordis_host, bundles=None, audit=False)
        result = await calendar_source.gather_calendar()
        assert fetched == [True] and "observer_source_status" not in result
        row = await job_status.status_row(CALENDAR_CONTEXT_STATUS_KEY)
        assert (row["state"], row["reason"]) == ("ok", "")
    finally:
        await calendar_seam.detach()


@pytest.mark.asyncio
async def test_the_calendar_seams_boot_window_only_skips_the_fetch(monkeypatch, tmp_path):
    fetched = _calendar_fetch(monkeypatch, tmp_path)
    from src.runtime_plugins.calendar_seam import calendar_seam
    calendar_seam.begin()
    try:
        result = await calendar_source.gather_calendar()
    finally:
        await calendar_seam.detach()
    assert fetched == [] and result["observer_source_status"] == "degraded"
    assert await job_status.status_row(CALENDAR_CONTEXT_STATUS_KEY) is None


@pytest.mark.asyncio
async def test_a_degraded_calendar_source_degrades_the_refreshed_context(monkeypatch, tmp_path):
    fetched = _calendar_fetch(monkeypatch, tmp_path)
    await _seed()
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.calendar_seam import calendar_seam
    await adapter_gate.attach(cordis_host, bundles=None, audit=False)
    await calendar_seam.attach(cordis_host, bundles=("seraph-edge",), audit=False)
    monkeypatch.setattr(manager_module, "_active_observer_definitions", lambda: [("calendar", "calendar")])
    try:
        ctx = await ContextManager().refresh()
    finally:
        await calendar_seam.detach()
    assert fetched == []
    assert (ctx.data_quality, ctx.data_quality_reason) == ("degraded", "source_degraded:calendar")


# ------------------------------------------------------------------ retention stays allowed

@pytest.mark.asyncio
async def test_screen_retention_still_deletes_existing_data_while_the_observer_is_blocked(monkeypatch, tmp_path):
    from config.settings import settings
    from src.db.engine import get_session
    from src.scheduler.jobs import screen_cleanup
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "workspace"))
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(tmp_path / "shots"))
    monkeypatch.setenv("SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR", str(tmp_path / "archive"))
    (tmp_path / "workspace").mkdir()
    events: list[dict] = []

    async def record(**kwargs):
        events.append(kwargs)
    monkeypatch.setattr(screen_cleanup, "log_scheduler_job_event", record)
    await _attach_lost_cordis_child()
    old = datetime.now(timezone.utc) - timedelta(days=settings.screen_observation_retention_days + 30)
    async with get_session() as session:
        session.add(ScreenObservation(id="expired", app_name="Editor", timestamp=old))
        session.add(ScreenObservation(id="current", app_name="Editor"))

    await screen_cleanup.run_screen_cleanup()

    async with get_session() as session:
        remaining = (await session.execute(select(ScreenObservation.id))).scalars().all()
    assert remaining == ["current"]
    assert [(item["outcome"], item["details"]["deleted_count"], item["details"]["observer_domain_block"])
            for item in events] == [("succeeded", 1, "cordis_boot_proof_missing")]
    # Retention is never refused, so it records no block of its own.
    assert await job_status.status_row("screen_cleanup") is None


# ------------------------------------------------------------------ inventory

def test_the_inventory_owns_the_gated_and_the_deliberately_ungated_observer_rows():
    from src.runtime_plugins.inventory import OWNERS, _JOB, _LS
    owned = {entry.key: entry.domain for entry in OWNERS if entry.domain == OBSERVER_DOMAIN}
    for symbol in ("src.observer.sources.calendar_source:gather_calendar",
                   "src.observer.manager:ContextManager._start_bundle_delivery",
                   f"{_LS}context_manager.refresh]",
                   f"{_LS}context_manager.use_saved_modes]",
                   f"{_LS}context_manager.use_strictest_modes]",
                   f"{_JOB}screen_cleanup]",
                   "src.scheduler.jobs.screen_cleanup:_cleanup_capture_uploads"):
        assert owned.get(symbol) == OBSERVER_DOMAIN, symbol

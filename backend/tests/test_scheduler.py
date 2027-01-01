import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

from src.models.schemas import WSResponse
from src.scheduler.connection_manager import BroadcastResult, ConnectionManager
from src.runtime_plugins.profiles import SCREENSHOT_FOLDER_INGEST_ROW, SCREENSHOT_OBSERVATION_DIGEST_ROW
from tests.support.composition import set_row_default, set_scheduler_default
from tests.model_fabric_support import model_fabric_workspace  # noqa: F401


# ── ConnectionManager ──────────────────────────────────────


class TestConnectionManager:
    def test_connect_and_disconnect(self):
        mgr = ConnectionManager()
        ws = MagicMock()
        mgr.connect(ws)
        assert mgr.active_count == 1
        mgr.disconnect(ws)
        assert mgr.active_count == 0

    def test_disconnect_unknown_is_noop(self):
        mgr = ConnectionManager()
        ws = MagicMock()
        mgr.disconnect(ws)  # should not raise
        assert mgr.active_count == 0

    def test_multiple_connections(self):
        mgr = ConnectionManager()
        ws1, ws2, ws3 = MagicMock(), MagicMock(), MagicMock()
        mgr.connect(ws1)
        mgr.connect(ws2)
        mgr.connect(ws3)
        assert mgr.active_count == 3
        mgr.disconnect(ws2)
        assert mgr.active_count == 2

    @pytest.mark.asyncio
    async def test_broadcast_sends_to_all(self):
        mgr = ConnectionManager()
        ws1 = AsyncMock()
        ws2 = AsyncMock()
        mgr.connect(ws1)
        mgr.connect(ws2)

        msg = WSResponse(type="proactive", content="hello")
        result = await mgr.broadcast(msg)

        expected_payload = msg.model_dump_json()
        ws1.send_text.assert_called_once_with(expected_payload)
        ws2.send_text.assert_called_once_with(expected_payload)
        assert result == BroadcastResult(
            attempted_connections=2,
            delivered_connections=2,
            failed_connections=0,
        )

    @pytest.mark.asyncio
    async def test_broadcast_removes_dead_connections(self):
        mgr = ConnectionManager()
        alive = AsyncMock()
        dead = AsyncMock()
        dead.send_text.side_effect = RuntimeError("connection closed")
        mgr.connect(alive)
        mgr.connect(dead)
        assert mgr.active_count == 2

        msg = WSResponse(type="ambient", content="tick", state="idle")
        result = await mgr.broadcast(msg)

        alive.send_text.assert_called_once()
        assert mgr.active_count == 1
        assert result == BroadcastResult(
            attempted_connections=2,
            delivered_connections=1,
            failed_connections=1,
        )

    @pytest.mark.asyncio
    async def test_broadcast_no_connections(self):
        mgr = ConnectionManager()
        msg = WSResponse(type="proactive", content="nobody home")
        result = await mgr.broadcast(msg)  # should not raise
        assert result == BroadcastResult(
            attempted_connections=0,
            delivered_connections=0,
            failed_connections=0,
        )


# ── Scheduler engine ───────────────────────────────────────


class TestSchedulerEngine:
    def test_disabled_returns_none(self, monkeypatch):
        set_scheduler_default(monkeypatch, False)
        with patch("src.scheduler.engine.settings") as mock_settings:
            # SCHEDULER_ENABLED is retired (#1337): the settings value is never read.
            mock_settings.scheduler_enabled = True
            from src.scheduler.engine import init_scheduler
            result = init_scheduler()
            assert result is None

    @pytest.mark.asyncio
    async def test_enabled_starts_and_registers_jobs(self, monkeypatch):
        set_scheduler_default(monkeypatch, True)
        with patch("src.scheduler.engine.settings") as mock_settings:
            mock_settings.memory_consolidation_interval_min = 30
            mock_settings.goal_check_interval_hours = 4
            mock_settings.calendar_scan_interval_min = 15
            mock_settings.strategist_interval_min = 15
            mock_settings.morning_briefing_hour = 8
            mock_settings.evening_review_hour = 21
            mock_settings.activity_digest_hour = 20
            mock_settings.weekly_review_hour = 18
            mock_settings.user_timezone = "UTC"
            mock_settings.screenshot_folder_analysis_interval_seconds = 1
            # The retired env flags (#1339, #1340) are not read: the rows keep these startup runs unarmed.
            set_row_default(monkeypatch, SCREENSHOT_FOLDER_INGEST_ROW, False)
            set_row_default(monkeypatch, SCREENSHOT_OBSERVATION_DIGEST_ROW, False)

            from src.scheduler.engine import init_scheduler, shutdown_scheduler
            scheduler = init_scheduler()
            try:
                assert scheduler is not None
                assert scheduler.running
                job_ids = {j.id for j in scheduler.get_jobs()}
                assert job_ids == {
                    "memory_consolidation",
                    "goal_check",
                    "calendar_scan",
                    "strategist_tick",
                    "daily_briefing",
                    "evening_review",
                    "activity_digest",
                    "end_of_day_goal_report",
                    "screenshot_folder_ingest",
                    "screenshot_folder_analysis",
                    "screenshot_observation_digest",
                    "weekly_activity_review",
                    "screen_cleanup",
                    "cordis_mail_retention",
                    "inference_ledger_verification",
                    "nightly_judgment_rule_drafting",
                    "connector_triage_ingest",
                    "standing_goal_driver",
                    "research_dossier_daily",
                    "entity_wiki_daily_rollup",
                    "entity_wiki_daily_extract_proposals",
                    "entity_wiki_weekly_rollup",
                    "work_board_dispatch",
                    "guardian_opportunity_assessment",
                    "goal_public_discovery",
                    "programme_daily_digest",
                }
                nightly_rules = scheduler.get_job("nightly_judgment_rule_drafting")
                assert nightly_rules is not None
                assert nightly_rules.coalesce is True and nightly_rules.max_instances == 1
                connector_triage = scheduler.get_job("connector_triage_ingest")
                assert connector_triage is not None
                assert connector_triage.trigger.interval.total_seconds() == 10 * 60
                assert connector_triage.coalesce is True and connector_triage.max_instances == 1
                assert connector_triage.misfire_grace_time == 120
                standing_goal_driver = scheduler.get_job("standing_goal_driver")
                assert standing_goal_driver is not None
                assert standing_goal_driver.trigger.interval.total_seconds() == 5 * 60
                assert standing_goal_driver.coalesce is True and standing_goal_driver.max_instances == 1
                assert standing_goal_driver.misfire_grace_time == 120
                research_dossier_daily = scheduler.get_job("research_dossier_daily")
                assert research_dossier_daily is not None
                assert research_dossier_daily.coalesce is True and research_dossier_daily.max_instances == 1
                assert research_dossier_daily.misfire_grace_time == 300
                entity_wiki_daily = scheduler.get_job("entity_wiki_daily_rollup")
                assert entity_wiki_daily is not None
                assert entity_wiki_daily.coalesce is True and entity_wiki_daily.max_instances == 1
                assert entity_wiki_daily.misfire_grace_time == 300
                entity_wiki_extract = scheduler.get_job("entity_wiki_daily_extract_proposals")
                assert entity_wiki_extract is not None
                assert entity_wiki_extract.coalesce is True and entity_wiki_extract.max_instances == 1
                assert entity_wiki_extract.misfire_grace_time == 300
                entity_wiki_weekly = scheduler.get_job("entity_wiki_weekly_rollup")
                assert entity_wiki_weekly is not None
                assert entity_wiki_weekly.coalesce is True and entity_wiki_weekly.max_instances == 1
                assert entity_wiki_weekly.misfire_grace_time == 300
                digest = scheduler.get_job("programme_daily_digest")
                assert digest.trigger.interval.total_seconds() == 60
                assert digest.coalesce is True and digest.max_instances == 1
                assert digest.misfire_grace_time == 60
                discovery = scheduler.get_job("goal_public_discovery")
                assert discovery.trigger.interval.total_seconds() == 60
                assert discovery.coalesce is True and discovery.max_instances == 1
                assert discovery.misfire_grace_time == 60
                screenshot_analysis_job = scheduler.get_job("screenshot_folder_analysis")
                assert screenshot_analysis_job is not None
                assert screenshot_analysis_job.trigger.interval.total_seconds() == 1
                assert screenshot_analysis_job.coalesce is True
                assert screenshot_analysis_job.max_instances == 1
                await self._assert_cordis_mail_retention_job(scheduler)
            finally:
                shutdown_scheduler()

    @staticmethod
    async def _assert_cordis_mail_retention_job(scheduler):
        """The registered job itself sweeps globally, expires stale handoffs and never raises."""
        import time
        from src.runtime_plugins import bound_adapters

        retention = scheduler.get_job("cordis_mail_retention")
        assert retention.trigger.interval.total_seconds() == 15 * 60
        assert retention.coalesce is True and retention.max_instances == 1
        stale = time.monotonic() - bound_adapters.HANDOFF_TTL_SECONDS - 1
        bound_adapters._handoff["scheduler-stale"] = (stale, {"plain_text": "x"})
        bound_adapters._handoff["scheduler-fresh"] = (time.monotonic(), {"plain_text": "y"})
        purge = AsyncMock(side_effect=[1, RuntimeError("storage fault")])
        try:
            with patch.object(bound_adapters, "purge_cordis_mail_results", purge):
                await retention.func()
                assert purge.await_args_list[0].args == () and purge.await_args_list[0].kwargs == {}
                assert "scheduler-stale" not in bound_adapters._handoff
                assert "scheduler-fresh" in bound_adapters._handoff
                # A failing sweep is logged and retried next interval, never raised into the scheduler.
                await retention.func()
            assert purge.await_count == 2
        finally:
            bound_adapters._handoff.pop("scheduler-stale", None)
            bound_adapters._handoff.pop("scheduler-fresh", None)

    def test_startup_next_run_only_when_enabled(self):
        from src.scheduler.engine import _startup_next_run

        assert _startup_next_run(False) is None
        assert _startup_next_run(True) is not None

    @pytest.mark.asyncio
    async def test_async_job_wrapper_tracks_coroutine_lifetime(self):
        from src.scheduler.engine import _async_job_wrapper

        completed = False
        gate = asyncio.Event()

        async def slow_job():
            nonlocal completed
            await gate.wait()
            completed = True

        wrapper = _async_job_wrapper(
            slow_job,
            asyncio.get_running_loop(),
            job_id="slow_job",
        )
        task = asyncio.create_task(wrapper())
        await asyncio.sleep(0)

        assert not completed
        assert not task.done()

        gate.set()
        await task

        assert completed

    @pytest.mark.asyncio
    async def test_async_job_wrapper_binds_unique_model_service_identity_and_cleans_up(self, db):
        # The wrapper reads the job's durable status row (#1025 D2), so it needs the test database.
        from src.approval.runtime import get_current_trust_principal
        from src.scheduler.engine import _async_job_wrapper
        from src.security.trust_contract import AuthorityGrant, PrincipalType

        observed = []

        async def model_job():
            observed.append(get_current_trust_principal())

        wrapper = _async_job_wrapper(
            model_job,
            asyncio.get_running_loop(),
            job_id="daily_briefing",
            allow_model_inference=True,
        )
        await wrapper()
        await wrapper()

        assert len(observed) == 2
        assert all(principal is not None for principal in observed)
        assert all(principal.principal_type is PrincipalType.SERVICE for principal in observed)
        assert all(principal.grants == (AuthorityGrant.MODEL_INFERENCE,) for principal in observed)
        assert observed[0].job_id.startswith("scheduler:daily_briefing:")
        assert observed[0].job_id != observed[1].job_id
        assert get_current_trust_principal() is None

    @pytest.mark.asyncio
    async def test_async_job_wrapper_does_not_grant_model_inference_to_non_model_job(self, db, model_fabric_workspace):
        """ADR-035 retired world: with a usable NEAR TEE text slot the route is
        active, so the canonical context reaches the identity fence, and a
        non-model scheduler job is refused for lacking model_inference."""
        from src.approval.runtime import get_current_trust_principal
        from src.model_fabric.caller_context import build_canonical_inference_context
        from src.model_fabric.configuration import effective_workload_policy
        from src.model_fabric.retirement import openrouter_retired
        from src.scheduler.engine import _async_job_wrapper
        from tests.near_tee_support import write_near_tee_text_configuration

        assert openrouter_retired() is True
        write_near_tee_text_configuration()
        assert effective_workload_policy("daily_briefing").allowed_provider_kinds == ("near_tee",)
        observed = []

        async def non_model_job():
            principal = get_current_trust_principal()
            assert principal is not None
            assert principal.grants == ()
            with pytest.raises(PermissionError, match="lacks model_inference authority"):
                build_canonical_inference_context(
                    "daily_briefing",
                    payload="private briefing",
                    output_tokens=100,
                    timeout_seconds=10,
                    job_id=principal.job_id,
                )
            observed.append("non_model")

        async def model_job():
            # Control: the same route with the model grant passes the fence,
            # so the refusal above is the grant check, not a route denial.
            principal = get_current_trust_principal()
            context = build_canonical_inference_context(
                "daily_briefing",
                payload="private briefing",
                output_tokens=100,
                timeout_seconds=10,
                job_id=principal.job_id,
            )
            assert context.allowed_provider_kinds == ("near_tee",)
            observed.append("model")

        await _async_job_wrapper(non_model_job, asyncio.get_running_loop(), job_id="screen_cleanup")()
        await _async_job_wrapper(model_job, asyncio.get_running_loop(), job_id="daily_briefing",
            allow_model_inference=True)()
        assert observed == ["non_model", "model"]

    def test_shutdown_when_not_running(self):
        from src.scheduler.engine import shutdown_scheduler
        # Should not raise even if nothing is running
        shutdown_scheduler()

    @pytest.mark.asyncio
    async def test_sync_scheduled_jobs_registers_and_removes_dynamic_jobs(self, async_db, monkeypatch):
        from src.scheduler.engine import init_scheduler, shutdown_scheduler, sync_scheduled_jobs
        from src.scheduler.scheduled_jobs import scheduled_job_repository

        set_scheduler_default(monkeypatch, True)
        with patch("src.scheduler.engine.settings") as mock_settings:
            mock_settings.memory_consolidation_interval_min = 30
            mock_settings.goal_check_interval_hours = 4
            mock_settings.calendar_scan_interval_min = 15
            mock_settings.strategist_interval_min = 15
            mock_settings.morning_briefing_hour = 8
            mock_settings.evening_review_hour = 21
            mock_settings.activity_digest_hour = 20
            mock_settings.weekly_review_hour = 18
            mock_settings.user_timezone = "UTC"
            mock_settings.screenshot_folder_analysis_interval_seconds = 1
            # The retired env flags (#1339, #1340) are not read: the rows keep these startup runs unarmed.
            set_row_default(monkeypatch, SCREENSHOT_FOLDER_INGEST_ROW, False)
            set_row_default(monkeypatch, SCREENSHOT_OBSERVATION_DIGEST_ROW, False)

            scheduler = init_scheduler()
            assert scheduler is not None
            try:
                job = await scheduled_job_repository.create_job(
                    name="Morning check",
                    cron="0 9 * * *",
                    timezone_name="UTC",
                    target_type="message",
                    content="Stand up and review priorities.",
                    intervention_type="advisory",
                    urgency=3,
                    workflow_name="",
                    workflow_args_json="",
                    session_id="s1",
                    created_by_session_id="s1",
                )
                await sync_scheduled_jobs()

                dynamic_ids = {job.id for job in scheduler.get_jobs() if job.id.startswith("user_cron:")}
                assert dynamic_ids == {f"user_cron:{job['id']}"}

                await scheduled_job_repository.delete_job(job["id"])
                await sync_scheduled_jobs()
                dynamic_ids = {job.id for job in scheduler.get_jobs() if job.id.startswith("user_cron:")}
                assert dynamic_ids == set()
            finally:
                shutdown_scheduler()


# ── Memory consolidation job ───────────────────────────────


class TestMemoryConsolidationJob:
    @pytest.mark.asyncio
    async def test_consolidates_recent_sessions(self, async_db):
        from src.db.models import Session, Message
        from src.scheduler.jobs.memory_consolidation import run_memory_consolidation

        # Create a session with a recent message
        async with async_db() as db:
            session = Session(id="test-session-1", title="Test")
            db.add(session)
            msg = Message(session_id="test-session-1", role="user", content="hello world")
            db.add(msg)

        with patch(
            "src.scheduler.jobs.memory_consolidation.consolidate_session",
            new_callable=AsyncMock,
        ) as mock_consolidate:
            await run_memory_consolidation()
            mock_consolidate.assert_called_once_with("test-session-1")

    @pytest.mark.asyncio
    async def test_skips_old_sessions(self, async_db):
        from datetime import datetime, timedelta, timezone
        from src.db.models import Session
        from src.scheduler.jobs.memory_consolidation import run_memory_consolidation

        # Create a session updated >1 hour ago
        old_time = datetime.now(timezone.utc) - timedelta(hours=2)
        async with async_db() as db:
            session = Session(id="old-session", title="Old", updated_at=old_time)
            db.add(session)

        with patch(
            "src.scheduler.jobs.memory_consolidation.consolidate_session",
            new_callable=AsyncMock,
        ) as mock_consolidate:
            await run_memory_consolidation()
            mock_consolidate.assert_not_called()

    @pytest.mark.asyncio
    async def test_continues_on_individual_failure(self, async_db):
        from src.db.models import Session, Message
        from src.scheduler.jobs.memory_consolidation import run_memory_consolidation

        # Create two recent sessions
        async with async_db() as db:
            for i in range(2):
                session = Session(id=f"session-{i}", title=f"Test {i}")
                db.add(session)
                msg = Message(session_id=f"session-{i}", role="user", content="hi")
                db.add(msg)

        call_count = 0

        async def fail_first(session_id):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("consolidation error")

        with patch(
            "src.scheduler.jobs.memory_consolidation.consolidate_session",
            side_effect=fail_first,
        ):
            await run_memory_consolidation()
            # Should have attempted both despite first failing
            assert call_count == 2

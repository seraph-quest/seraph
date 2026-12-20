from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from smolagents import Tool

from config.settings import settings
from src.approval.exceptions import ApprovalRequired
from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.audit.repository import audit_repository
from src.observer.intervention_policy import DeliveryDecision, InterventionAction, InterventionDecision
from src.scheduler.scheduled_jobs import execute_scheduled_job, scheduled_job_repository
from src.db.models import ScheduledJob, Session
from src.security.trust_contract import AuthorityGrant, PrincipalType


class DummyWorkflowTool(Tool):
    name = "workflow_brief_sync"
    description = "Dummy workflow"
    inputs = {"topic": {"type": "string", "description": "Topic"}}
    output_type = "string"

    def __init__(self):
        super().__init__()
        self.seen_session_id = None
        self.seen_principal = None

    def forward(self, topic: str) -> str:
        self.seen_session_id = get_current_session_id()
        self.seen_principal = get_current_trust_principal()
        return f"done:{topic}"


@pytest.mark.asyncio
async def test_create_scheduled_job_falls_back_invalid_timezone(async_db):
    with patch.object(settings, "user_timezone", "UTC"):
        job = await scheduled_job_repository.create_job(
            name="Morning check",
            cron="0 9 * * *",
            timezone_name="Mars/Phobos",
            target_type="message",
            content="Stand up and review priorities.",
            intervention_type="advisory",
            urgency=3,
            workflow_name="",
            workflow_args_json="",
            session_id="s1",
            created_by_session_id="s1",
        )

    assert job["trigger_spec"]["timezone"] == "UTC"
    assert job["action_type"] == "deliver_message"


@pytest.mark.asyncio
async def test_execute_scheduled_job_delivers_message(async_db):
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

    with patch(
        "src.scheduler.scheduled_jobs.deliver_or_queue",
        AsyncMock(
            return_value=InterventionDecision(
                action=InterventionAction.act,
                reason="scheduled",
                delivery_decision=DeliveryDecision.deliver,
                should_cost_budget=False,
            )
        ),
    ) as mock_deliver:
        await execute_scheduled_job(job["id"])

    stored = await scheduled_job_repository.get_job(job["id"])
    assert stored is not None
    assert stored["last_outcome"] == "delivered"
    assert stored["last_error"] is None
    assert stored["last_run_at"] is not None
    assert mock_deliver.await_args.kwargs["is_scheduled"] is True
    assert mock_deliver.await_args.kwargs["session_id"] == "s1"


@pytest.mark.asyncio
async def test_execute_scheduled_job_records_durable_run_history_and_audits_lifecycle(async_db):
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

    with patch(
        "src.scheduler.scheduled_jobs.deliver_or_queue",
        AsyncMock(
            return_value=InterventionDecision(
                action=InterventionAction.act,
                reason="scheduled",
                delivery_decision=DeliveryDecision.deliver,
                should_cost_budget=False,
            )
        ),
    ):
        await execute_scheduled_job(job["id"])

    runs = await scheduled_job_repository.list_run_history(job_id=job["id"], limit=10)
    assert len(runs) == 1
    assert runs[0]["scheduled_job_id"] == job["id"]
    assert runs[0]["status"] == "finished"
    assert runs[0]["outcome"] == "delivered"
    assert runs[0]["metadata"]["delivery_outcome"] == "delivered"

    events = await audit_repository.list_events(limit=20)
    event_types = {
        event["event_type"]
        for event in events
        if event["tool_name"] == f"user_cron:{job['id']}"
    }
    assert "scheduler_job_created" in event_types
    assert "scheduler_job_triggered" in event_types
    assert "scheduler_job_succeeded" in event_types


@pytest.mark.asyncio
async def test_paused_scheduled_job_records_no_fire_history_and_resume_fires(async_db):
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
    await scheduled_job_repository.set_enabled(job["id"], False)

    mock_deliver = AsyncMock(
        return_value=InterventionDecision(
            action=InterventionAction.act,
            reason="scheduled",
            delivery_decision=DeliveryDecision.deliver,
            should_cost_budget=False,
        )
    )
    with patch("src.scheduler.scheduled_jobs.deliver_or_queue", mock_deliver):
        await execute_scheduled_job(job["id"])

    mock_deliver.assert_not_awaited()
    runs = await scheduled_job_repository.list_run_history(job_id=job["id"], limit=10)
    assert runs[0]["status"] == "skipped"
    assert runs[0]["outcome"] == "skipped_disabled"
    assert runs[0]["metadata"]["skip_reason"] == "job_disabled"

    await scheduled_job_repository.set_enabled(job["id"], True)
    with patch("src.scheduler.scheduled_jobs.deliver_or_queue", mock_deliver):
        await execute_scheduled_job(job["id"])

    assert mock_deliver.await_count == 1
    runs = await scheduled_job_repository.list_run_history(job_id=job["id"], limit=10)
    assert [run["outcome"] for run in runs] == ["delivered", "skipped_disabled"]

    events = await audit_repository.list_events(limit=30)
    event_types = {
        event["event_type"]
        for event in events
        if event["tool_name"] == f"user_cron:{job['id']}"
    }
    assert "scheduler_job_paused" in event_types
    assert "scheduler_job_skipped" in event_types
    assert "scheduler_job_resumed" in event_types


@pytest.mark.asyncio
async def test_execute_scheduled_job_runs_wrapped_workflow_with_session_context(async_db):
    workflow = type("Workflow", (), {"name": "brief-sync", "tool_name": "workflow_brief_sync", "enabled": True})()
    tool = DummyWorkflowTool()

    with patch("src.scheduler.scheduled_jobs.workflow_manager.get_workflow", return_value=workflow):
        job = await scheduled_job_repository.create_job(
            name="Workflow check",
            cron="0 9 * * *",
            timezone_name="UTC",
            target_type="workflow",
            content="",
            intervention_type="advisory",
            urgency=3,
            workflow_name="brief-sync",
            workflow_args_json='{"topic":"guardian"}',
            session_id="s1",
            created_by_session_id="s1",
        )
        with patch("src.agent.factory.get_tools", return_value=[tool]):
            await execute_scheduled_job(job["id"])

    stored = await scheduled_job_repository.get_job(job["id"])
    assert stored is not None
    assert stored["last_outcome"] == "succeeded"
    assert tool.seen_session_id == "s1"
    assert tool.seen_principal is not None
    assert tool.seen_principal.principal_id == "service:scheduled-workflow"
    assert tool.seen_principal.principal_type is PrincipalType.SERVICE
    assert tool.seen_principal.grants == (AuthorityGrant.CAPABILITY_EXECUTE,)
    assert tool.seen_principal.session_id == "s1"
    assert tool.seen_principal.job_id.startswith("scheduled-job:")
    assert get_current_session_id() is None
    assert get_current_trust_principal() is None


@pytest.mark.asyncio
async def test_execute_scheduled_job_records_approval_required(async_db):
    workflow = type("Workflow", (), {"name": "brief-sync", "tool_name": "workflow_brief_sync", "enabled": True})()
    failing_tool = MagicMock(name="workflow_brief_sync")
    failing_tool.name = "workflow_brief_sync"
    failing_tool.side_effect = ApprovalRequired(
        approval_id="approval-123",
        session_id="s1",
        tool_name="workflow_brief_sync",
        risk_level="high",
        summary="needs approval",
    )

    with patch("src.scheduler.scheduled_jobs.workflow_manager.get_workflow", return_value=workflow):
        job = await scheduled_job_repository.create_job(
            name="Workflow check",
            cron="0 9 * * *",
            timezone_name="UTC",
            target_type="workflow",
            content="",
            intervention_type="advisory",
            urgency=3,
            workflow_name="brief-sync",
            workflow_args_json="{}",
            session_id="s1",
            created_by_session_id="s1",
        )
        with patch("src.agent.factory.get_tools", return_value=[failing_tool]):
            await execute_scheduled_job(job["id"])

    stored = await scheduled_job_repository.get_job(job["id"])
    assert stored is not None
    assert stored["last_outcome"] == "approval_required"
    assert stored["last_approval_id"] == "approval-123"


@pytest.mark.asyncio
async def test_execute_scheduled_job_uses_persisted_delivery_outcome(async_db):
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

    async def _fake_deliver(message, **kwargs):
        message.intervention_id = "intervention-1"
        return InterventionDecision(
            action=InterventionAction.act,
            reason="scheduled",
            delivery_decision=DeliveryDecision.deliver,
            should_cost_budget=False,
        )

    with (
        patch("src.scheduler.scheduled_jobs.deliver_or_queue", AsyncMock(side_effect=_fake_deliver)),
        patch(
            "src.guardian.feedback.guardian_feedback_repository.get",
            AsyncMock(return_value=type("Intervention", (), {"latest_outcome": "failed"})()),
        ),
    ):
        await execute_scheduled_job(job["id"])

    stored = await scheduled_job_repository.get_job(job["id"])
    assert stored is not None
    assert stored["last_outcome"] == "failed"


@pytest.mark.asyncio
async def test_execute_scheduled_job_redacts_runtime_error_details(async_db):
    workflow = type("Workflow", (), {"name": "brief-sync", "tool_name": "workflow_brief_sync", "enabled": True})()
    failing_tool = MagicMock(name="workflow_brief_sync")
    failing_tool.name = "workflow_brief_sync"
    failing_tool.side_effect = RuntimeError("secret connector token leaked")

    with patch("src.scheduler.scheduled_jobs.workflow_manager.get_workflow", return_value=workflow):
        job = await scheduled_job_repository.create_job(
            name="Workflow check",
            cron="0 9 * * *",
            timezone_name="UTC",
            target_type="workflow",
            content="",
            intervention_type="advisory",
            urgency=3,
            workflow_name="brief-sync",
            workflow_args_json="{}",
            session_id="s1",
            created_by_session_id="s1",
        )
        with patch("src.agent.factory.get_tools", return_value=[failing_tool]):
            await execute_scheduled_job(job["id"])

    stored = await scheduled_job_repository.get_job(job["id"])
    assert stored is not None
    assert stored["last_outcome"] == "failed"
    assert stored["last_error"] == "RuntimeError"


@pytest.mark.asyncio
async def test_update_scheduled_job_backfills_new_session_reference(async_db):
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

    updated = await scheduled_job_repository.update_job(
        job["id"],
        session_id="s2",
    )

    assert updated is not None
    assert updated["session_id"] == "s2"

    stored = await scheduled_job_repository.get_job(job["id"])
    assert stored is not None
    assert stored["session_id"] == "s2"


@pytest.mark.asyncio
async def test_sync_scheduled_jobs_skips_invalid_rows_and_keeps_valid_jobs(async_db, monkeypatch):
    from src.scheduler.engine import init_scheduler, shutdown_scheduler, sync_scheduled_jobs
    from src.runtime_plugins.profiles import SCREENSHOT_FOLDER_INGEST_ROW, SCREENSHOT_OBSERVATION_DIGEST_ROW
    from tests.support.composition import set_row_default, set_scheduler_default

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
        # #1361: these gates arm an immediate startup run (no delay), so the
        # digest/ingest jobs fired on this test's loop and were still pending (an
        # aiosqlite connect) when it closed. The jobs this test checks never depend
        # on them, so they stay unarmed here. Their env flags are retired
        # (#1339, #1340): the rows decide, so the rows are off for this test.
        set_row_default(monkeypatch, SCREENSHOT_FOLDER_INGEST_ROW, False)
        set_row_default(monkeypatch, SCREENSHOT_OBSERVATION_DIGEST_ROW, False)

        scheduler = init_scheduler()
        assert scheduler is not None
        try:
            # No job is armed to run before the test's own work: both startup runs are unarmed.
            for job_id in ("screenshot_folder_ingest", "screenshot_folder_analysis", "screenshot_observation_digest"):
                assert scheduler.get_job(job_id).next_run_time is None, job_id
            async with async_db() as db:
                db.add(Session(id="s1", title="Test session"))
                await db.flush()
                db.add(
                    ScheduledJob(
                        id="broken-job",
                        name="Broken job",
                        enabled=True,
                        trigger_type="cron",
                        trigger_spec_json='{"cron":"","timezone":"UTC"}',
                        action_type="deliver_message",
                        action_spec_json='{"content":"broken","intervention_type":"advisory","urgency":3}',
                        session_id="s1",
                        created_by_session_id="s1",
                    )
                )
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
        finally:
            shutdown_scheduler()

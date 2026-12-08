import asyncio
from dataclasses import replace
from unittest.mock import patch, AsyncMock, MagicMock

import pytest

from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.audit.repository import audit_repository
from src.memory.repository import memory_repository
from src.observer.manager import ContextManager
from src.observer.sources.goal_source import gather_goals
from src.scheduler.engine import _async_job_wrapper
from src.security.trust_contract import PrincipalType, TrustPrincipal

# Every test here reaches the database (#1222).
pytestmark = pytest.mark.usefixtures("db")


_OWNER_SCOPE = {
    "owner_principal_id": "operator:test",
    "owner_session_id": "operator-session:test",
}


_STRATEGIST = TrustPrincipal("service:scheduler:strategist_tick", PrincipalType.SERVICE)


class TestGoalSource:
    @pytest.mark.asyncio
    async def test_no_goals(self, async_db):
        mock_repo = AsyncMock()
        mock_repo.list_goals.return_value = []

        with patch("src.goals.repository.goal_repository", mock_repo):
            result = await gather_goals(**_OWNER_SCOPE)

        assert result["active_goals_summary"] == ""
        events = await audit_repository.list_events(limit=5)
        assert any(
            event["event_type"] == "integration_empty_result"
            and event["tool_name"] == "observer_source:goals"
            and event["details"]["goal_count"] == 0
            for event in events
        )

    @pytest.mark.asyncio
    async def test_multiple_domains(self, async_db):
        goal1 = MagicMock(domain="productivity", title="Write docs")
        goal2 = MagicMock(domain="productivity", title="Review PR")
        goal3 = MagicMock(domain="health", title="Exercise")

        mock_repo = AsyncMock()
        mock_repo.list_goals.return_value = [goal1, goal2, goal3]

        with patch("src.goals.repository.goal_repository", mock_repo):
            result = await gather_goals(**_OWNER_SCOPE)

        summary = result["active_goals_summary"]
        assert "productivity" in summary
        assert "health" in summary
        assert "Write docs" in summary
        assert "Exercise" in summary
        events = await audit_repository.list_events(limit=5)
        assert any(
            event["event_type"] == "integration_succeeded"
            and event["tool_name"] == "observer_source:goals"
            and event["details"]["goal_count"] == 3
            and event["details"]["domain_count"] == 2
            for event in events
        )

    @pytest.mark.asyncio
    async def test_truncates_per_domain(self):
        goals = [MagicMock(domain="work", title=f"Task {i}") for i in range(5)]

        mock_repo = AsyncMock()
        mock_repo.list_goals.return_value = goals

        with patch("src.goals.repository.goal_repository", mock_repo):
            result = await gather_goals(**_OWNER_SCOPE)

        summary = result["active_goals_summary"]
        assert "(+2 more)" in summary

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, async_db):
        mock_repo = AsyncMock()
        mock_repo.list_goals.side_effect = RuntimeError("db error")

        with patch("src.goals.repository.goal_repository", mock_repo):
            result = await gather_goals(**_OWNER_SCOPE)

        assert result["active_goals_summary"] == ""
        # A failed read is not an empty goal list.
        assert (result["observer_source_status"], result["observer_source_reason"]) == ("degraded", "goal_read_failed")
        events = await audit_repository.list_events(limit=5)
        assert any(
            event["event_type"] == "integration_failed"
            and event["tool_name"] == "observer_source:goals"
            and event["details"]["error"] == "db error"
            for event in events
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("principal", [
        None,
        TrustPrincipal("service:scheduler:goal_check", PrincipalType.SERVICE),
        _STRATEGIST,
        TrustPrincipal("operator:test", PrincipalType.OPERATOR, operator_session_id="operator-session:test"),
    ], ids=["none", "scheduler", "strategist", "operator"])
    async def test_without_scope_leaves_goals_out_without_global_read(self, principal):
        """The result is shared, so not even the signed-in principal's own goals are read."""
        mock_repo = AsyncMock()
        tokens = set_runtime_context(None, "high_risk", trust_principal=principal)
        try:
            with patch("src.goals.repository.goal_repository", mock_repo):
                result = await gather_goals()
        finally:
            reset_runtime_context(tokens)

        assert result == {"active_goals_summary": "", "observer_source_status": "left_out"}
        mock_repo.list_goals.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope,principal", [
        ({"owner_principal_id": "operator:test"}, None),
        ({"owner_session_id": "operator-session:test"}, None),
        ({"service_id": "service:other"}, None),
        (_OWNER_SCOPE, TrustPrincipal("operator:other", PrincipalType.OPERATOR, operator_session_id="other")),
        ({"service_id": "service:strategist"}, None),
        ({"service_id": "service:scheduler:strategist_tick"}, _STRATEGIST),
        *(({"service_id": "service:strategist"}, replace(_STRATEGIST, **change)) for change in (
            {"principal_id": "service:other"},
            {"principal_id": "service:strategist"},
            {"principal_id": "service:scheduler:goal_check"},
            {"principal_id": "service:scheduler:strategist_tick:2"},
            {"principal_id": "service:scheduler:strategist_tick "},
            {"principal_id": "Service:Scheduler:Strategist_Tick"},
            {"principal_type": PrincipalType.OPERATOR},
            {"principal_type": PrincipalType.SERAPH_RUNTIME},
            {"principal_type": "unknown"},
            {"revoked": True},
            {"authenticated": False},
        )),
        (_OWNER_SCOPE, TrustPrincipal("operator:test", PrincipalType.OPERATOR, revoked=True,
                                      operator_session_id="operator-session:test")),
        (_OWNER_SCOPE, TrustPrincipal("operator:test", PrincipalType.OPERATOR, authenticated=False,
                                      operator_session_id="operator-session:test")),
        (_OWNER_SCOPE, TrustPrincipal("operator:test", PrincipalType.OPERATOR)),
    ])
    async def test_a_refused_scope_is_degraded_and_reads_nothing(self, scope, principal):
        mock_repo = AsyncMock()
        tokens = set_runtime_context(None, "high_risk", trust_principal=principal)
        try:
            with patch("src.goals.repository.goal_repository", mock_repo):
                result = await gather_goals(**scope)
        finally:
            reset_runtime_context(tokens)

        assert result == {"active_goals_summary": "", "observer_source_status": "degraded",
                          "observer_source_reason": "goal_scope_required"}
        mock_repo.list_goals.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_scheduled_strategist_is_the_only_global_read(self):
        """Through the scheduler's own wrapper, which builds the principal from the job id."""
        mock_repo = AsyncMock()
        mock_repo.list_goals.return_value = [MagicMock(domain="work", title="Ship it")]
        results = {}

        for job_id in ("strategist_tick", "goal_check", "daily_briefing", "user_cron:strategist_tick"):
            async def job(job_id=job_id):
                results[job_id] = await gather_goals(service_id="service:strategist")
            with patch("src.goals.repository.goal_repository", mock_repo):
                await _async_job_wrapper(job, asyncio.get_running_loop(), job_id=job_id)()

        assert results.pop("strategist_tick") == {"active_goals_summary": "work: Ship it"}
        assert {result["observer_source_reason"] for result in results.values()} == {"goal_scope_required"}
        mock_repo.list_goals.assert_awaited_once_with(status="active")

    @pytest.mark.asyncio
    async def test_no_other_context_or_memory_episode_holds_the_strategists_goals(self, async_db):
        """Not by its service id, in the shared context or an owner's, nor as a memory every owner can recall."""
        mock_repo = AsyncMock()
        mock_repo.list_goals.return_value = [MagicMock(domain="work", title="Private launch")]
        mgr = ContextManager()
        tokens = set_runtime_context(None, "high_risk", trust_principal=_STRATEGIST)
        try:
            with patch("src.goals.repository.goal_repository", mock_repo):
                ctx = await mgr.refresh(service_id="service:strategist")
            assert mgr.get_context(service_id="service:strategist").active_goals_summary == ctx.active_goals_summary
        finally:
            reset_runtime_context(tokens)
        assert ctx.active_goals_summary == "work: Private launch"
        for scope in ({"service_id": "service:strategist"}, {}, _OWNER_SCOPE):
            assert mgr.get_context(**scope).active_goals_summary == ""
        # A refused refresh neither sees nor replaces the strategist's own snapshot.
        assert (await mgr.refresh(service_id="service:strategist")).active_goals_summary == ""
        assert mgr._scoped_contexts[("service", "service:strategist")].active_goals_summary == "work: Private launch"
        episodes = await memory_repository.list_episodes(limit=50)
        assert not [episode for episode in episodes if "Private launch" in f"{episode.summary} {episode.content}"]

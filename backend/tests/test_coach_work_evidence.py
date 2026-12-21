"""Private, read-only work evidence without external providers."""

from datetime import timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select

from config.settings import settings
from src.audit.repository import audit_repository
from src.coach.evidence import EvidenceReadGrant, SOURCES, SourceEvidence
from src.db.coach_models import CoachJournalItem
from src.db.engine import get_session
from src.db.models import (
    AuditEvent, Goal, MemoryEpisode, MemoryEpisodeType, OperatorIdentity, OperatorSession,
    RuntimeCompositionState, WorkBoardAttempt,
    WorkBoardTask, WorkflowRunState,
)
from src.goals.repository import goal_repository
from src.memory.repository import memory_repository
from src.observer.context import CurrentContext
from src.observer.manager import context_manager
from src.runtime_plugins.calendar_seam import calendar_seam
from src.runtime_plugins.coach_seam import coach_seam
from src.runtime_plugins.ownership import DOMAIN_PROVIDERS, legacy_composition_digest
from src.utils.clock import get_clock
from tests.support.application import serving_app
from tests.test_coach_journal import coach_owners  # noqa: F401 - shared isolated fixture

# These tests prove local data boundaries and do not depend on host process sandboxing.
pytestmark = pytest.mark.usefixtures("real_process_sandbox_gate")


async def test_default_off_and_immediate_per_source_revocation(coach_owners, monkeypatch):
    from src.work_board import repository as board

    operator, other = coach_owners
    sources = (
        (goal_repository, "coach_evidence"),
        (board, "coach_work_evidence"),
        (audit_repository, "coach_briefing_evidence"),
        (memory_repository, "coach_report_evidence"),
        (context_manager, "coach_calendar_evidence"),
    )
    readers = []
    for source, (owner, method) in zip(SOURCES, sources, strict=True):
        reader = AsyncMock(return_value=SourceEvidence(source=source))
        readers.append(reader)
        monkeypatch.setattr(owner, method, reader)

    journal = coach_seam.journal()
    assert await journal.work_evidence(operator) == ()
    assert not any((await journal.work_evidence_settings(operator)).model_dump().values())
    for reader in readers:
        reader.assert_not_called()

    for index, source in enumerate(SOURCES):
        prefs = await journal.set_work_evidence_source(operator, source, True)
        assert [name for name, enabled in prefs.model_dump().items() if enabled] == [source]
        assert [evidence.source for evidence in await journal.work_evidence(operator)] == [source]
        grant = readers[index].call_args.args[1]
        assert grant.source == source and grant.operator.session_id == operator.session_id
        assert grant.activation == journal.activation
        while_enabled = [reader.await_count for reader in readers]
        await journal.set_work_evidence_source(operator, source, False)
        assert await journal.work_evidence(operator) == await journal.work_evidence(other) == ()
        assert while_enabled == [reader.await_count for reader in readers]

    assert [reader.await_count for reader in readers] == [1, 1, 1, 1, 1]
    async with get_session() as db:
        assert await db.scalar(select(func.count()).select_from(CoachJournalItem).where(
            CoachJournalItem.collection != "settings",
        )) == 0
        assert await db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.event_type == "coach_evidence_source_changed",
        )) == 10


async def test_owning_services_disclose_only_closed_summary_fields(coach_owners, monkeypatch):
    from src.observer import manager

    operator, foreign = coach_owners
    now = get_clock().now(timezone.utc)
    pair = {"owner_principal_id": operator.principal.principal_id, "owner_session_id": operator.session_id}
    async with get_session() as db:
        for domain in ("seraph.dispatch.v1", "seraph.audit.v1", "seraph.memory.v1", "seraph.observer.v1"):
            db.add(RuntimeCompositionState(
                runtime_domain=domain, owner_kind="legacy", epoch=1, composition_digest=legacy_composition_digest(domain),
                state="ready", provider=DOMAIN_PROVIDERS[domain],
            ))
        goal = Goal(title="Private goal title", due_date=now - timedelta(days=1), **pair)
        db.add(goal)
        db.add(Goal(title="Foreign goal", owner_principal_id=foreign.principal.principal_id, owner_session_id=foreign.session_id))
        task = WorkBoardTask(title="Private task text", body="Private raw message", goal_id=goal.id, idempotency_key="fixture", **pair)
        db.add(task)
        await db.flush()
        for status in ("succeeded", "blocked", "cancelled"):
            run = WorkflowRunState(
                run_identity=f"run-{status}", root_run_identity=f"run-{status}", workflow_name="fixture",
                status=status, owner_principal_id=operator.principal.principal_id, operator_session_id=operator.session_id,
                updated_at=now,
            )
            db.add(run)
            db.add(WorkBoardAttempt(task_id=task.task_id, workflow_run_id=run.run_identity, ended_at=now))
        db.add(AuditEvent(
            actor="system", event_type="scheduler_job_succeeded", tool_name="daily_briefing",
            summary="Private briefing summary", details_json='{"raw":"Private screenshot"}',
            created_at=now.replace(microsecond=0),
        ))
        db.add(MemoryEpisode(
            source_tool_name="end_of_day_goal_report", episode_type=MemoryEpisodeType.observer, content="Private screen narrative",
            metadata_json='{"artifact_schema":"seraph.end_of_day_goal_report.v1","kind":"end_of_day_goal_report","active_goal_count":2,"completed_goal_count":3,"screen_observation_count":999}',
            observed_at=now.replace(microsecond=0), created_at=now.replace(microsecond=0),
        ))
    monkeypatch.setattr(manager, "_active_observer_definitions", lambda: [("calendar", "calendar")])
    monkeypatch.setattr(calendar_seam, "phase", "attached")
    monkeypatch.setattr(calendar_seam, "evaluate", lambda: None)
    monkeypatch.setattr(context_manager, "get_context", lambda **_: CurrentContext(
        upcoming_events=[
            {"start": (now + timedelta(minutes=10)).isoformat(), "end": (now + timedelta(minutes=40)).isoformat(), "summary": "Private meeting"},
            {"start": (now + timedelta(minutes=25)).isoformat(), "end": (now + timedelta(minutes=55)).isoformat(), "description": "Private event text"},
        ],
        screen_context="Private screenshot",
    ))
    journal = coach_seam.journal()
    for source in SOURCES:
        await journal.set_work_evidence_source(operator, source, True)
    evidence = await journal.work_evidence(operator)
    assert [item.source for item in evidence] == ["goals", "work"]
    facts = {item.source: {fact.label: fact.count for fact in item.facts} for item in evidence}
    assert facts["goals"] == {
        "Active goals": 1, "Completed goals": 0, "Goals past due": 1,
        "Programme follow-through done": 0, "Programme follow-through blocked": 0,
    }
    assert facts["work"] == {"Work runs done": 1, "Work runs stuck": 1, "Work runs stopped": 1}
    assert "Private" not in repr(evidence)
    assert await journal.work_evidence(foreign) == ()

    grant = EvidenceReadGrant(operator, operator.operator_identity_id, journal.activation, "goals", 5)
    await journal.set_work_evidence_source(operator, "goals", False)
    async with get_session() as db:
        assert await goal_repository.coach_evidence(db, grant) is None

    # The legacy receipt and calendar feeds lack operator attribution, so
    # their bounded summaries are available only in a sole-operator workspace.
    async with get_session() as db:
        await db.execute(delete(OperatorSession).where(OperatorSession.id == foreign.session_id))
        await db.execute(delete(OperatorIdentity).where(OperatorIdentity.id == foreign.operator_identity_id))
    receipts = {item.source: item for item in await journal.work_evidence(operator)}
    observed = receipts["daily_briefing"].observed_at
    assert observed is not None and observed.utcoffset() == timedelta()
    assert {fact.label: fact.count for fact in receipts["calendar"].facts} == {"Recorded calendar busy minutes": 45}
    assert {fact.label: fact.count for fact in receipts["end_of_day_report"].facts} == {
        "Active goals": 2, "Completed goals": 3,
    }
    assert "Private" not in repr(receipts) and "999" not in repr(receipts)


async def test_http_consent_is_no_store_strict_and_revocable(coach_owners, monkeypatch):
    from src.auth.service import revoke_session

    operator, _ = coach_owners
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    async with AsyncClient(
        transport=ASGITransport(app=serving_app()), base_url="http://test",
        headers={"origin": "http://localhost:3001"},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as client:
        route = "/api/coach/evidence/settings"
        assert (await client.get(route)).headers["cache-control"] == "no-store"
        assert (await client.put(f"{route}/goals", json={"enabled": "true"})).status_code == 422
        settings_response = await client.put(f"{route}/goals", json={"enabled": True})
        assert settings_response.status_code == 200 and settings_response.json()["goals"] is True
        assert (await client.get("/api/coach/evidence")).json()[0]["source"] == "goals"
        await revoke_session(operator.session_id)
        assert (await client.get("/api/coach/evidence")).status_code == 401


async def test_turn_saves_exact_display_and_never_uses_evidence_as_transcript_input(coach_owners):
    from src.coach.conversation_contracts import CoachTurnInput

    operator, other = coach_owners
    journal = coach_seam.journal()
    await journal.set_work_evidence_source(operator, "goals", True)
    request = CoachTurnInput(thread_id="work_thread", message_id="one", expected_revision=0, text="Weekly review")
    first = await journal.settle_turn(operator, request, "What should you take from this week?")
    assert first.work_evidence is not None
    assert first.work_evidence.purpose == "reflection"
    assert [item.source for item in first.work_evidence.sources] == ["goals"]
    assert first.proposal is None

    await journal.set_work_evidence_source(operator, "goals", False)
    next_request = request.model_copy(update={"message_id": "two", "expected_revision": 1, "text": "Nothing to save."})
    context = await journal.prepare_turn(operator, next_request)
    assert [item.text for item in context.history] == [request.text, first.reply]
    second = await journal.settle_turn(operator, next_request, "What will you focus on?")
    assert second.work_evidence is None
    assert (await journal.prepare_turn(operator, request)).replay == first
    saved = await journal.thread_view(operator, request.thread_id, include_work_evidence=True)
    assert saved is not None and saved.work_evidence == {"reply-one": first.work_evidence}
    assert await journal.thread_view(other, request.thread_id, include_work_evidence=True) is None
    async with get_session() as db:
        assert await db.scalar(select(func.count()).select_from(CoachJournalItem).where(
            CoachJournalItem.collection.in_(("records", "principle_outcomes", "conversation_proposals")),
        )) == 0
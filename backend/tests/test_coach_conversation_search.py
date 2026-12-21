"""Tests for Coach search_records two-step conversation flow and ChatUIContext (#1617)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from config.settings import settings
from src.agent.direct_chat import (
    append_ui_context_instructions,
    format_ui_context_hint,
    run_direct_local_chat,
    stream_direct_local_chat,
)
from src.agent.session import session_manager
from src.auth.service import AuthenticatedOperator
from src.coach.conversation import _INSTRUCTIONS, _generate_adoption
from src.coach.conversation_contracts import CoachTurnContext, CoachTurnInput, canonical_digest
from src.coach.conversation_modes import CoachMode
from src.coach.journal_models import KeelRecord
from src.coach.preset import MAX_STEPS as COACH_MAX_STEPS, PRESET_ID as COACH_PRESET_ID, preset_digest as coach_preset_digest
from src.coach.record_tools import (
    SEARCH_RECORDS_TOOL_NAME,
    SearchRecordsInput,
    conversation_tool_schemas,
    parse_search_records_args,
)
from src.models.schemas import ChatRequest, ChatUIContext, WSMessage
from src.runtime_plugins.agent_turns import expected_decisions, validate_step_candidate
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal


def _operator() -> AuthenticatedOperator:
    now = datetime.now(timezone.utc)
    return AuthenticatedOperator(
        principal=TrustPrincipal(
            principal_id="operator:coach-search-test",
            principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.MODEL_INFERENCE,),
        ),
        session_id="session-coach-search",
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=2),
    )


def _record(
    record_id: str,
    kind: str,
    title: str,
    *,
    status: str = "active",
    confirmed: int = 1,
    deleted_at: int | None = None,
) -> KeelRecord:
    return KeelRecord(
        id=record_id,
        type=kind,  # type: ignore[arg-type]
        title=title,
        status=status,
        data="{}",
        confirmed=confirmed,  # type: ignore[arg-type]
        thread_id=None,
        due_at=None,
        created_at=100,
        updated_at=100,
        deleted_at=deleted_at,
    )


def _tool_answer(name: str, arguments: object, *, call_id: str = "call_1", content: str = ""):
    return SimpleNamespace(
        content=content,
        tool_calls=[
            SimpleNamespace(
                id=call_id,
                function=SimpleNamespace(name=name, arguments=arguments),
            )
        ],
    )


def _text_answer(content: str):
    return SimpleNamespace(content=content, tool_calls=[])


class _FakeCordisTurn:
    """Simulated CordisTurn validating every projection against Cordis sequencer rules."""

    def __init__(self) -> None:
        self.surface_pins: list[str] = []
        self.events: list[tuple[str, dict]] = []
        self.preset_id = COACH_PRESET_ID
        self.preset_digest = coach_preset_digest()
        self.max_steps = COACH_MAX_STEPS

    async def pin_surface(self, digest: str) -> None:
        if self.surface_pins and self.surface_pins[0] != digest:
            raise AssertionError("surface_digest changed mid-turn")
        self.surface_pins.append(digest)

    async def decide(self, kind: str, *, step_index: int, call_count: int = 0, output_digest: str) -> list[str]:
        projection = {
            "schema_version": 1,
            "kind": kind,
            "call_count": call_count,
            "step_index": step_index,
            "max_steps": self.max_steps,
            "preset_id": self.preset_id,
            "preset_digest": self.preset_digest,
            "output_ref": f"turn-output:{output_digest[:24]}",
            "admitted_role": "coach",
        }
        candidate = {
            "schema_version": 1,
            "method": "agent-loop.startTurn",
            "turn_ref": "cordis-turn:coach-search-test",
            "projection": projection,
        }
        validate_step_candidate(candidate, coach=True)
        decisions = expected_decisions(projection)
        assert decisions is not None
        self.events.append(("decide", {"kind": kind, "step_index": step_index, "call_count": call_count}))
        return decisions

    async def tool_intent(self, *, step_index: int, call_index: int, tool_name: str) -> None:
        self.events.append(("tool_intent", {"step_index": step_index, "call_index": call_index, "tool_name": tool_name}))

    async def tool_outcome(
        self, *, step_index: int, call_index: int, tool_name: str, outcome: str, details: dict | None = None,
    ) -> None:
        self.events.append((
            "tool_outcome",
            {"step_index": step_index, "call_index": call_index, "tool_name": tool_name, "outcome": outcome},
        ))


def test_coach_instructions_mention_single_search_records_budget() -> None:
    assert "search_records at most once per turn" in _INSTRUCTIONS


def test_parse_search_records_args_validates_strictly() -> None:
    parsed = parse_search_records_args({"query": "  meetings  ", "kind": "principle", "limit": 3})
    assert parsed == SearchRecordsInput(query="meetings", kind="principle", limit=3)

    for bad in (
        {"query": "   "},
        {"query": "meetings", "kind": "goal"},
        {"query": "meetings", "limit": 0},
        {"query": "meetings", "limit": 11},
        {"query": "meetings", "limit": "5"},
        {"query": "meetings", "extra": "nope"},
    ):
        with pytest.raises(ValidationError):
            parse_search_records_args(bad)


@pytest.mark.asyncio
async def test_coach_search_records_then_text_reply(monkeypatch) -> None:
    operator = _operator()
    turn = _FakeCordisTurn()
    prior = CoachTurnContext(mode=CoachMode.REFLECT, history=())
    request = CoachTurnInput(
        thread_id="thread-search-1",
        message_id="msg-1",
        expected_revision=0,
        text="What principles did I note about meetings?",
    )

    long_title = "Protect one focus hour before meetings " * 10
    records = [
        _record("coach_secret_1", "principle", long_title, status="active", confirmed=1),
        _record("coach_secret_2", "pain", "Skipped lunch after meetings", status="unreflected", confirmed=0),
        _record("coach_secret_3", "principle", "Deleted principle", status="active", confirmed=1, deleted_at=123),
    ]
    mock_journal = SimpleNamespace(search_records=AsyncMock(return_value=records))
    monkeypatch.setattr("src.coach.conversation.coach_seam", SimpleNamespace(journal=lambda: mock_journal))

    step_calls: list[tuple[list[dict], list[dict]]] = []

    async def fake_step(_op, _turn, messages, tools, _provider_reason):
        step_calls.append(([dict(m) for m in messages], list(tools)))
        if len(step_calls) == 1:
            return _tool_answer(
                SEARCH_RECORDS_TOOL_NAME,
                {"query": "meetings", "kind": "principle", "limit": 2},
                call_id="call_search_99",
            )
        return _text_answer("You noted one active principle about protecting a focus hour. Which part feels hardest?")

    monkeypatch.setattr("src.coach.conversation.complete_own_server_step", fake_step)

    adoption, final_step = await _generate_adoption(operator, turn, prior, request)
    await turn.decide("final_answer", step_index=final_step, output_digest=adoption.output_digest())

    assert final_step == 2
    assert adoption.proposed_record is None
    assert "protecting a focus hour" in adoption.generated_reply
    mock_journal.search_records.assert_awaited_once_with(operator, "meetings", limit=100)

    assert len(step_calls) == 2
    step1_tools = [t["function"]["name"] for t in step_calls[0][1]]
    step2_tools = [t["function"]["name"] for t in step_calls[1][1]]
    assert SEARCH_RECORDS_TOOL_NAME in step1_tools
    assert SEARCH_RECORDS_TOOL_NAME not in step2_tools
    assert len(step2_tools) == 6
    assert turn.surface_pins == [canonical_digest({"tools": conversation_tool_schemas(allow_search=True)})]

    step2_messages = step_calls[1][0]
    assert step2_messages[-2]["role"] == "assistant"
    assert step2_messages[-2]["tool_calls"][0]["id"] == "call_search_99"
    assert step2_messages[-1]["role"] == "tool"
    assert step2_messages[-1]["tool_call_id"] == "call_search_99"
    payload = json.loads(step2_messages[-1]["content"])
    assert payload == {
        "matches": [
            {
                "kind": "principle",
                "status": "active",
                "title": long_title[:200],
                "confirmed": True,
            }
        ]
    }
    assert "coach_secret_1" not in step2_messages[-1]["content"]

    assert turn.events == [
        ("decide", {"kind": "tool_calls", "step_index": 1, "call_count": 1}),
        ("tool_intent", {"step_index": 1, "call_index": 0, "tool_name": "search_records"}),
        ("tool_outcome", {"step_index": 1, "call_index": 0, "tool_name": "search_records", "outcome": "succeeded"}),
        ("decide", {"kind": "final_answer", "step_index": 2, "call_count": 0}),
    ]


@pytest.mark.asyncio
async def test_coach_search_records_then_save_principle_proposal(monkeypatch) -> None:
    operator = _operator()
    turn = _FakeCordisTurn()
    prior = CoachTurnContext(mode=CoachMode.PRINCIPLE, history=())
    request = CoachTurnInput(
        thread_id="thread-search-2",
        message_id="msg-2",
        expected_revision=0,
        text="When meetings overrun, I will protect one hour.",
    )

    mock_journal = SimpleNamespace(
        search_records=AsyncMock(return_value=[
            _record("coach_1", "pain", "Meetings overran all afternoon", status="unreflected", confirmed=1),
        ])
    )
    monkeypatch.setattr("src.coach.conversation.coach_seam", SimpleNamespace(journal=lambda: mock_journal))

    step_num = 0

    async def fake_step(_op, _turn, _messages, tools, _provider_reason):
        nonlocal step_num
        step_num += 1
        if step_num == 1:
            assert SEARCH_RECORDS_TOOL_NAME in [t["function"]["name"] for t in tools]
            return _tool_answer(SEARCH_RECORDS_TOOL_NAME, {"query": "meetings"}, call_id="call_search_1")
        assert SEARCH_RECORDS_TOOL_NAME not in [t["function"]["name"] for t in tools]
        return _tool_answer(
            "save_principle",
            {"if_trigger": "meetings overrun", "then_action": "protect one hour"},
            call_id="call_save_1",
        )

    monkeypatch.setattr("src.coach.conversation.complete_own_server_step", fake_step)

    adoption, final_step = await _generate_adoption(operator, turn, prior, request)
    await turn.decide("final_answer", step_index=final_step, output_digest=adoption.output_digest())

    assert final_step == 3
    assert adoption.generated_reply == "Would you like to keep this record?"
    assert adoption.proposed_record is not None
    assert adoption.proposed_record.type == "principle"
    assert adoption.proposed_record.status == "active"
    assert adoption.proposed_record.data == {"if_trigger": "meetings overrun", "then_action": "protect one hour"}

    assert turn.events == [
        ("decide", {"kind": "tool_calls", "step_index": 1, "call_count": 1}),
        ("tool_intent", {"step_index": 1, "call_index": 0, "tool_name": "search_records"}),
        ("tool_outcome", {"step_index": 1, "call_index": 0, "tool_name": "search_records", "outcome": "succeeded"}),
        ("decide", {"kind": "tool_calls", "step_index": 2, "call_count": 1}),
        ("tool_intent", {"step_index": 2, "call_index": 0, "tool_name": "save_principle"}),
        ("tool_outcome", {"step_index": 2, "call_index": 0, "tool_name": "save_principle", "outcome": "no_effect"}),
        ("decide", {"kind": "final_answer", "step_index": 3, "call_count": 0}),
    ]


@pytest.mark.asyncio
async def test_coach_invalid_search_records_args_fail_closed(monkeypatch) -> None:
    operator = _operator()
    turn = _FakeCordisTurn()
    prior = CoachTurnContext(mode=CoachMode.AUTO, history=())
    request = CoachTurnInput(
        thread_id="thread-search-3",
        message_id="msg-3",
        expected_revision=0,
        text="Look up my notes",
    )

    mock_journal = SimpleNamespace(search_records=AsyncMock())
    monkeypatch.setattr("src.coach.conversation.coach_seam", SimpleNamespace(journal=lambda: mock_journal))

    calls_seen = 0

    async def fake_step(_op, _turn, _messages, _tools, _provider_reason):
        nonlocal calls_seen
        calls_seen += 1
        return _tool_answer(SEARCH_RECORDS_TOOL_NAME, {"query": "   ", "unknown": 1})

    monkeypatch.setattr("src.coach.conversation.complete_own_server_step", fake_step)

    adoption, final_step = await _generate_adoption(operator, turn, prior, request)
    await turn.decide("final_answer", step_index=final_step, output_digest=adoption.output_digest())

    assert calls_seen == 1
    mock_journal.search_records.assert_not_awaited()
    assert final_step == 2
    assert adoption.proposed_record is None
    assert adoption.generated_reply == "What would you like me to look up in your journal?"
    assert turn.events == [
        ("decide", {"kind": "tool_calls", "step_index": 1, "call_count": 1}),
        ("tool_intent", {"step_index": 1, "call_index": 0, "tool_name": "search_records"}),
        ("tool_outcome", {"step_index": 1, "call_index": 0, "tool_name": "search_records", "outcome": "no_effect"}),
        ("decide", {"kind": "final_answer", "step_index": 2, "call_count": 0}),
    ]


@pytest.mark.asyncio
async def test_coach_step2_never_offers_or_runs_search_records(monkeypatch) -> None:
    operator = _operator()
    turn = _FakeCordisTurn()
    prior = CoachTurnContext(mode=CoachMode.AUTO, history=())
    request = CoachTurnInput(
        thread_id="thread-search-4",
        message_id="msg-4",
        expected_revision=0,
        text="Search again please",
    )

    mock_journal = SimpleNamespace(search_records=AsyncMock(return_value=[]))
    monkeypatch.setattr("src.coach.conversation.coach_seam", SimpleNamespace(journal=lambda: mock_journal))

    step2_tools_offered: list[str] = []
    step_num = 0

    async def fake_step(_op, _turn, _messages, tools, _provider_reason):
        nonlocal step_num
        step_num += 1
        if step_num == 1:
            return _tool_answer(SEARCH_RECORDS_TOOL_NAME, {"query": "first"})
        step2_tools_offered.extend(t["function"]["name"] for t in tools)
        return _tool_answer(SEARCH_RECORDS_TOOL_NAME, {"query": "second"}, call_id="call_2")

    monkeypatch.setattr("src.coach.conversation.complete_own_server_step", fake_step)

    adoption, final_step = await _generate_adoption(operator, turn, prior, request)
    await turn.decide("final_answer", step_index=final_step, output_digest=adoption.output_digest())

    assert SEARCH_RECORDS_TOOL_NAME not in step2_tools_offered
    assert len(step2_tools_offered) == 6
    mock_journal.search_records.assert_awaited_once_with(operator, "first", limit=5)
    assert final_step == 3
    assert adoption.proposed_record is None
    assert adoption.generated_reply == "What would you like to clarify before saving?"


def test_chat_ui_context_validation_and_rejection() -> None:
    for section in ("home", "inbox", "today", "work", "goals", "library", "reports", "coach", "settings", "connections", "approvals"):
        ctx = ChatUIContext(active_section=section)
        req = ChatRequest(message="Hello", ui_context={"active_section": section})
        ws = WSMessage(type="message", message="Hello", ui_context={"active_section": section})
        assert req.ui_context == ctx
        assert ws.ui_context == ctx
        assert format_ui_context_hint(ctx) == f"UI context: operator is currently viewing the '{section}' section."

    assert format_ui_context_hint(None) is None
    assert format_ui_context_hint(ChatUIContext()) is None

    for model_cls, payload in (
        (ChatUIContext, {"active_section": "unknown"}),
        (ChatUIContext, {"active_section": "today", "extra": "nope"}),
        (ChatRequest, {"message": "Hello", "ui_context": {"active_section": "invalid"}}),
        (ChatRequest, {"message": "Hello", "ui_context": {"active_section": "today", "evil": 1}}),
        (WSMessage, {"type": "message", "message": "Hello", "ui_context": {"active_section": "invalid"}}),
        (WSMessage, {"type": "message", "message": "Hello", "ui_context": {"active_section": "coach", "extra": True}}),
    ):
        with pytest.raises(ValidationError):
            model_cls.model_validate(payload)


def test_append_ui_context_instructions_helper() -> None:
    agent = SimpleNamespace(instructions="Base instructions.")
    append_ui_context_instructions(agent, ChatUIContext(active_section="goals"))
    assert agent.instructions == (
        "Base instructions.\n\nUI context: operator is currently viewing the 'goals' section."
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("mocked_canonical_inference_context")
async def test_direct_chat_includes_ui_context_hint_in_system_prompt_only() -> None:
    captured: list[list[dict[str, str]]] = []
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Hi there."))])

    def fake_completion(**kwargs):
        captured.append(kwargs["messages"])
        return response

    async def fake_stream(**kwargs):
        captured.append(kwargs["messages"])
        yield "Hi"

    with (
        patch.object(settings, "model_max_tokens", 4096),
        patch.object(settings, "runtime_profile_preferences", "chat_agent=openrouter"),
        patch("src.agent.direct_chat.completion_with_fallback_sync", side_effect=fake_completion),
        patch("src.agent.direct_chat.stream_completion_with_fallback", side_effect=fake_stream),
    ):
        reply = await run_direct_local_chat(
            "Hello",
            runtime_path="chat_agent",
            is_onboarding=False,
            ui_context=ChatUIContext(active_section="work"),
        )
        deltas = [
            d
            async for d in stream_direct_local_chat(
                "Hello",
                runtime_path="chat_agent",
                is_onboarding=False,
                ui_context=ChatUIContext(active_section="reports"),
            )
        ]

    assert reply == "Hi there."
    assert deltas == ["Hi"]
    assert "UI context: operator is currently viewing the 'work' section." in captured[0][0]["content"]
    assert captured[0][1] == {"role": "user", "content": "Hello"}
    assert "UI context: operator is currently viewing the 'reports' section." in captured[1][0]["content"]
    assert captured[1][1] == {"role": "user", "content": "Hello"}


@pytest.mark.asyncio
async def test_rest_regular_agent_turn_injects_ui_context_without_altering_persisted_message(client, monkeypatch) -> None:
    monkeypatch.setattr("src.api.chat.should_use_direct_local_chat", lambda *args, **kwargs: False)
    skip_resp = await client.post("/api/user/onboarding/skip")
    assert skip_resp.status_code == 200, skip_resp.text

    fake_agent = SimpleNamespace(instructions="Base system instructions.", run=MagicMock(return_value="Checked reports."))
    with (
        patch(
            "src.api.chat.get_current_trust_principal",
            return_value=TrustPrincipal(
                principal_id="operator:test",
                principal_type=PrincipalType.OPERATOR,
                grants=(AuthorityGrant.MODEL_INFERENCE,),
            ),
        ),
        patch("src.api.chat.build_guardian_state", AsyncMock(return_value=MagicMock())),
        patch("src.api.chat.build_agent", return_value=fake_agent),
    ):
        response = await client.post(
            "/api/chat",
            json={"message": "Summarize this page", "ui_context": {"active_section": "reports"}},
        )

    assert response.status_code == 200, response.text
    assert response.json()["response"] == "Checked reports."
    fake_agent.run.assert_called_once_with("Summarize this page")
    assert "UI context: operator is currently viewing the 'reports' section." in fake_agent.instructions
    history = await session_manager.get_messages(response.json()["session_id"])
    assert history[0]["content"] == "Summarize this page"


def test_ws_regular_agent_turn_injects_ui_context_without_altering_persisted_message() -> None:
    from tests.test_websocket import _close_sync_client_with_db, _make_sync_client_with_db

    client, patches, stack = _make_sync_client_with_db()
    fake_agent = SimpleNamespace(
        instructions="Base WS instructions.",
        managed_agents={},
        run=MagicMock(return_value=[SimpleNamespace()]),
    )

    def _run(message, stream=True):
        from smolagents import FinalAnswerStep

        yield FinalAnswerStep("Reviewed goals.")

    fake_agent.run.side_effect = _run
    try:
        with (
            patch(
                "src.api.ws.get_or_create_profile",
                AsyncMock(return_value=SimpleNamespace(onboarding_completed=True)),
            ),
            patch("src.api.ws.build_guardian_state", AsyncMock(return_value=MagicMock())),
            patch("src.api.ws.build_agent", return_value=fake_agent),
            client.websocket_connect("/ws/chat") as ws,
        ):
            ws.send_text(
                json.dumps(
                    {
                        "type": "message",
                        "message": "What should I focus on?",
                        "ui_context": {"active_section": "goals"},
                    }
                )
            )
            frames: list[dict[str, object]] = []
            for _ in range(8):
                frame = json.loads(ws.receive_text())
                if frame.get("intervention_type") == "proactive_bundle":
                    continue
                frames.append(frame)
                if frame.get("type") == "final":
                    break

        assert frames[-1]["type"] == "final"
        assert frames[-1]["content"] == "Reviewed goals."
        fake_agent.run.assert_called_once_with("What should I focus on?", stream=True)
        assert "UI context: operator is currently viewing the 'goals' section." in fake_agent.instructions
    finally:
        _close_sync_client_with_db(patches, stack)


@pytest.mark.asyncio
async def test_search_records_kind_filter_fetches_full_window_before_filtering(monkeypatch) -> None:
    operator = _operator()
    turn = _FakeCordisTurn()
    prior = CoachTurnContext(mode=CoachMode.PRINCIPLE, history=())
    request = CoachTurnInput(
        thread_id="thread-search-kind",
        message_id="msg-search-kind",
        expected_revision=0,
        text="Find my principles about decisions",
    )
    mixed_records = [
        _record(f"pain_{idx}", "pain", f"Pain {idx}", status="unreflected", confirmed=1)
        for idx in range(6)
    ] + [
        _record("prin_1", "principle", "Check baseline first", status="active", confirmed=1)
    ]
    mock_journal = SimpleNamespace(search_records=AsyncMock(return_value=mixed_records))
    monkeypatch.setattr("src.coach.conversation.coach_seam", SimpleNamespace(journal=lambda: mock_journal))

    captured_messages = []
    responses = iter([
        _tool_answer(SEARCH_RECORDS_TOOL_NAME, {"query": "decision", "kind": "principle", "limit": 2}),
        _text_answer("You already wrote 'Check baseline first'."),
    ])

    async def fake_step(_operator, _turn, messages, _tools, _block):
        captured_messages.append(list(messages))
        return next(responses)

    monkeypatch.setattr("src.coach.conversation.complete_own_server_step", fake_step)

    adoption, final_step = await _generate_adoption(operator, turn, prior, request)
    await turn.decide("final_answer", step_index=final_step, output_digest=adoption.output_digest())

    mock_journal.search_records.assert_awaited_once_with(operator, "decision", limit=100)
    tool_payload = json.loads(captured_messages[1][-1]["content"])
    assert tool_payload["matches"] == [
        {"kind": "principle", "status": "active", "title": "Check baseline first", "confirmed": True},
    ]
    assert adoption.generated_reply == "You already wrote 'Check baseline first'."

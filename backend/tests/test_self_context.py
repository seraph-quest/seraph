"""Tests for native Self-Context (SessionContextGraph + lossless history folding) and structured context_window."""

from unittest.mock import patch

import pytest

from src.agent.context_window import (
    ContextBlockKind,
    build_structured_context_window,
)
from src.agent.self_context import (
    ContextNodeKind,
    build_session_context_state,
    extract_context_graph,
    unfold_span,
)


def _msg(
    role: str,
    content: str,
    *,
    msg_id: str | None = None,
    tool_used: str | None = None,
    tool_calls: list[dict] | None = None,
) -> dict:
    payload: dict = {"role": role, "content": content, "created_at": "2026-12-25T00:00:00"}
    if msg_id is not None:
        payload["id"] = msg_id
    if tool_used is not None:
        payload["tool_used"] = tool_used
    if tool_calls is not None:
        payload["tool_calls"] = tool_calls
    return payload


class TestExtractContextGraph:
    def test_extracts_all_typed_node_kinds_deterministically(self):
        messages = [
            _msg("user", "Goal: ship native self-context in backend/src/agent/self_context.py for #1754", msg_id="m1"),
            _msg("user", "Constraint: must not make any LLM calls during folding", msg_id="m2"),
            _msg("assistant", "Decision: we will use deterministic span hashing for lossless unfold", msg_id="m3"),
            _msg("user", "Task: add read-only context-state endpoint and UI inspector", msg_id="m4"),
        ]

        graph = extract_context_graph(messages)
        kinds = {node.kind for node in graph.nodes}

        assert ContextNodeKind.GOAL in kinds
        assert ContextNodeKind.CONSTRAINT in kinds
        assert ContextNodeKind.DECISION in kinds
        assert ContextNodeKind.TASK in kinds
        assert ContextNodeKind.ARTIFACT_REF in kinds

        artifact_summaries = {n.summary for n in graph.by_kind(ContextNodeKind.ARTIFACT_REF)}
        assert "backend/src/agent/self_context.py" in artifact_summaries
        assert "#1754" in artifact_summaries

        # Determinism check
        graph_again = extract_context_graph(messages)
        assert [n.model_dump() for n in graph.nodes] == [n.model_dump() for n in graph_again.nodes]

    def test_deduplicates_repeated_nodes(self):
        messages = [
            _msg("user", "Goal: keep folding lossless", msg_id="m1"),
            _msg("assistant", "Goal: keep folding lossless", msg_id="m2"),
        ]
        graph = extract_context_graph(messages)
        goals = graph.by_kind(ContextNodeKind.GOAL)
        assert len(goals) == 1
        assert goals[0].source_message_id == "m1"


class TestLosslessFoldUnfold:
    def test_within_budget_leaves_all_turns_active(self):
        messages = [_msg("user", f"short turn {i}", msg_id=f"m{i}") for i in range(6)]
        state = build_session_context_state(messages, token_budget=10000, keep_first=2, keep_recent=3)

        assert state.folded_spans == []
        assert state.folded_turn_count == 0
        assert state.active_turn_count == 6
        assert state.total_turn_count == 6
        assert state.active_turn_indices == [0, 1, 2, 3, 4, 5]

    def test_over_budget_folds_losslessly_and_unfolds_verbatim(self):
        messages = [
            _msg(
                "user" if i % 2 == 0 else "assistant",
                f"Turn {i}: " + ("detailed analysis payload " * 30),
                msg_id=f"msg-{i}",
            )
            for i in range(15)
        ]
        messages[4]["content"] = "Decision: keep append-only session log untouched " + ("detail " * 40)
        original_snapshot = [dict(m) for m in messages]

        state = build_session_context_state(
            messages,
            token_budget=250,
            keep_first=2,
            keep_recent=4,
        )

        # Original append-only list is never mutated
        assert messages == original_snapshot
        assert len(state.folded_spans) == 1

        span = state.folded_spans[0]
        assert span.start_turn_index == 2
        assert span.end_turn_index == 11
        assert span.turn_count == 9
        assert span.message_ids == [f"msg-{i}" for i in range(2, 11)]
        assert state.folded_turn_count == 9
        assert state.active_turn_count == 6
        assert state.active_turn_indices == [0, 1, 11, 12, 13, 14]
        assert span.extracted_node_ids  # Decision from turn 4 captured

        # Lossless round-trip unfold recovers exact original turns verbatim
        recovered = unfold_span(messages, span.span_id)
        assert recovered == original_snapshot[2:11]

        # Also works when spans list is explicitly supplied
        recovered_with_spans = unfold_span(messages, span.span_id, spans=state.folded_spans)
        assert recovered_with_spans == original_snapshot[2:11]

    def test_unfold_fails_closed_on_unknown_or_tampered_span_id(self):
        messages = [_msg("user", f"turn {i}", msg_id=f"m{i}") for i in range(10)]
        state = build_session_context_state(
            [_msg("user", f"turn {i} " + ("word " * 50), msg_id=f"m{i}") for i in range(10)],
            token_budget=100,
            keep_first=1,
            keep_recent=2,
        )
        span_id = state.folded_spans[0].span_id

        with pytest.raises(KeyError):
            unfold_span(messages, "span:invalid")

        with pytest.raises(KeyError):
            unfold_span(messages[:3], span_id)

        # Tampered message ID triggers digest mismatch
        tampered = [dict(m) for m in messages]
        tampered[2]["id"] = "tampered-id"
        with pytest.raises(KeyError):
            unfold_span(tampered, span_id)


class TestStructuredContextWindow:
    def test_classifies_tool_turns_and_accounts_budget_with_zero_llm_calls(self):
        messages = [
            _msg("user", "Goal: inspect repo status in backend/src/agent/context_window.py", msg_id="m0"),
            _msg("assistant", "Calling tool", msg_id="m1", tool_calls=[{"name": "git_status"}]),
            _msg("tool", "clean working tree", msg_id="m2", tool_used="git_status"),
            _msg("assistant", "Working tree is clean.", msg_id="m3"),
        ]
        with patch(
            "src.agent.context_window.completion_with_fallback_sync",
            side_effect=AssertionError("LLM must not be called"),
        ):
            structured = build_structured_context_window(
                messages,
                token_budget=5000,
                keep_first=1,
                keep_recent=2,
                session_id="sess-struct",
                use_llm_summary=False,
            )

        kinds = [block.kind for block in structured.blocks]
        assert ContextBlockKind.CONTEXT_GRAPH in kinds
        assert ContextBlockKind.USER in kinds
        assert ContextBlockKind.TOOL_CALL in kinds
        assert ContextBlockKind.TOOL_RESULT in kinds
        assert ContextBlockKind.ASSISTANT in kinds
        assert structured.budget.budget_tokens == 5000
        assert structured.budget.estimated_tokens > 0
        assert structured.budget.folded_turn_count == 0
        assert structured.budget.active_turn_count == 4
        assert structured.budget.within_budget is True

    def test_over_budget_deterministic_folding_makes_zero_llm_calls(self):
        messages = [
            _msg("user", f"Turn {i}: " + ("context data " * 60), msg_id=f"m{i}")
            for i in range(12)
        ]
        with patch(
            "src.agent.context_window.completion_with_fallback_sync",
            side_effect=AssertionError("LLM must not be called in deterministic mode"),
        ):
            structured = build_structured_context_window(
                messages,
                token_budget=250,
                keep_first=1,
                keep_recent=2,
                session_id="sess-fold",
                use_llm_summary=False,
            )

        folded_blocks = [b for b in structured.blocks if b.kind == ContextBlockKind.FOLDED_SUMMARY]
        assert len(folded_blocks) == 1
        assert folded_blocks[0].span_id == structured.folded_spans[0].span_id
        assert folded_blocks[0].folded_turn_count == 9
        assert structured.budget.folded_turn_count == 9
        assert structured.budget.active_turn_count == 3
        assert unfold_span(messages, folded_blocks[0].span_id) == messages[1:10]

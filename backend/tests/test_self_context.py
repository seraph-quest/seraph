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
        messages = [_msg("user", f"turn {i} " + ("word " * 50), msg_id=f"m{i}") for i in range(10)]
        state = build_session_context_state(
            messages,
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
        tampered_id = [dict(m) for m in messages]
        tampered_id[2]["id"] = "tampered-id"
        with pytest.raises(KeyError):
            unfold_span(tampered_id, span_id)

        # Tampered message content triggers digest mismatch
        tampered_content = [dict(m) for m in messages]
        tampered_content[2]["content"] = "mutated content"
        with pytest.raises(KeyError):
            unfold_span(tampered_content, span_id)

        # Tampered message role triggers digest mismatch
        tampered_role = [dict(m) for m in messages]
        tampered_role[2]["role"] = "assistant"
        with pytest.raises(KeyError):
            unfold_span(tampered_role, span_id)

    def test_unfold_returns_deep_copy_protecting_source_messages(self):
        messages = [
            _msg("user", f"turn {i} " + ("word " * 50), msg_id=f"m{i}", tool_calls=[{"name": "ls"}])
            for i in range(8)
        ]
        state = build_session_context_state(messages, token_budget=100, keep_first=1, keep_recent=2)
        recovered = unfold_span(messages, state.folded_spans[0].span_id)
        recovered[0]["content"] = "caller mutation"
        recovered[0]["tool_calls"][0]["name"] = "mutated"
        assert messages[1]["content"] != "caller mutation"
        assert messages[1]["tool_calls"][0]["name"] == "ls"

    def test_graph_prioritizes_semantic_nodes_and_excludes_internal_roles(self):
        messages = [
            _msg("step", "Goal: internal step noise should be ignored", msg_id="s0"),
            _msg("error", "Constraint: internal error noise should be ignored", msg_id="e0"),
            _msg("system", "Decision: system prompt noise should be ignored", msg_id="sys0"),
            _msg("tool", "Goal: untrusted tool output should be ignored", msg_id="t0"),
            _msg("tool_result", "Constraint: untrusted tool result should be ignored", msg_id="tr0"),
            *[
                _msg("user", f"Check file backend/src/mod_{i}.py", msg_id=f"art-{i}")
                for i in range(45)
            ],
            _msg("user", "Goal: preserve semantic goal over artifact flood", msg_id="g1"),
            _msg("assistant", "Decision: keep newest artifact refs when capped", msg_id="d1"),
        ]
        graph = extract_context_graph(messages)
        assert len(graph.nodes) == 40
        summaries = [n.summary for n in graph.nodes]
        assert "preserve semantic goal over artifact flood" in summaries
        assert "keep newest artifact refs when capped" in summaries
        assert not any(
            "internal step noise" in s
            or "internal error noise" in s
            or "system prompt noise" in s
            or "untrusted tool" in s
            for s in summaries
        )
        # Newest artifact refs retained, oldest evicted
        assert "backend/src/mod_44.py" in summaries
        assert "backend/src/mod_0.py" not in summaries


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

    def test_classifies_step_error_system_roles_distinctly_from_user(self):
        messages = [
            _msg("step", "Running step 1", msg_id="m0"),
            _msg("error", "Tool timeout", msg_id="m1"),
            _msg("system", "System notice", msg_id="m2"),
        ]
        structured = build_structured_context_window(messages, token_budget=5000, use_llm_summary=False)
        kinds = [b.kind for b in structured.blocks]
        assert kinds == [ContextBlockKind.STEP, ContextBlockKind.ERROR, ContextBlockKind.SYSTEM]
        assert ContextBlockKind.USER not in kinds

    def test_tight_budget_skips_graph_injection_when_no_headroom(self):
        messages = [
            _msg("user", f"Goal: goal number {i} " + ("payload " * 30), msg_id=f"m{i}")
            for i in range(12)
        ]
        structured = build_structured_context_window(
            messages,
            token_budget=80,
            keep_first=1,
            keep_recent=2,
            use_llm_summary=False,
        )
        assert not any(b.kind == ContextBlockKind.CONTEXT_GRAPH for b in structured.blocks)

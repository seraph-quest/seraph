"""Token-aware structured context window for conversation history."""

import hashlib
import logging
import math
from enum import StrEnum
from functools import lru_cache
from typing import Any

import tiktoken
from pydantic import BaseModel, Field

from config.settings import settings
from src.agent.self_context import (
    FoldedSpan,
    SessionContextGraph,
    build_session_context_state,
)
from src.approval.runtime import get_current_trust_principal, reset_runtime_context, set_runtime_context
from src.audit.runtime import log_background_task_event_sync
from src.model_fabric.caller_context import build_canonical_inference_context

logger = logging.getLogger(__name__)

_summary_cache: dict[str, str] = {}
_encoding_failure_logged = False
completion_with_fallback_sync = None


class ContextBlockKind(StrEnum):
    """Typed block categories inside an assembled context window."""

    USER = "user"
    ASSISTANT = "assistant"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    STEP = "step"
    ERROR = "error"
    SYSTEM = "system"
    FOLDED_SUMMARY = "folded_summary"
    CONTEXT_GRAPH = "context_graph"


class ContextTurnBlock(BaseModel):
    """A single structured block in the assembled context window."""

    kind: ContextBlockKind
    content: str
    token_count: int = 0
    turn_index: int | None = None
    message_id: str | None = None
    role: str | None = None
    tool_name: str | None = None
    span_id: str | None = None
    folded_turn_count: int = 0


class ContextWindowBudget(BaseModel):
    """Explicit token and turn accounting for an assembled context window."""

    estimated_tokens: int
    budget_tokens: int
    folded_turn_count: int
    active_turn_count: int
    total_turn_count: int = 0
    within_budget: bool = True


class StructuredContextWindow(BaseModel):
    """Structured context window with blocks, token budget, graph, and lossless spans."""

    blocks: list[ContextTurnBlock] = Field(default_factory=list)
    budget: ContextWindowBudget
    graph: SessionContextGraph = Field(default_factory=SessionContextGraph)
    folded_spans: list[FoldedSpan] = Field(default_factory=list)
    rendered_text: str = ""
    prefix_digest: str = ""


@lru_cache(maxsize=1)
def _load_encoding():
    return tiktoken.get_encoding("cl100k_base")


def _get_encoding():
    global _encoding_failure_logged
    try:
        return _load_encoding()
    except Exception:
        logger.warning(
            "Failed to load tiktoken encoding, using approximate token counts",
            exc_info=not _encoding_failure_logged,
        )
        _encoding_failure_logged = True
        return None


def _count_tokens(text: str) -> int:
    if not text:
        return 0

    encoding = _get_encoding()
    if encoding is None:
        # Rough fallback: GPT-style tokenization is often around 3-4 chars/token.
        return max(1, math.ceil(len(text) / 4))

    return len(encoding.encode(text))


def _format_messages(messages: list[dict]) -> str:
    lines = []
    for msg in messages:
        role = msg.get("role", "unknown").capitalize()
        content = msg.get("content", "")
        lines.append(f"{role}: {content}")
    return "\n".join(lines)


def _summarize_middle(messages: list[dict], session_id: str, range_key: str) -> str:
    """Summarize the middle section of conversation history via LLM."""
    cache_key = f"{session_id}:{range_key}"
    if cache_key in _summary_cache:
        return _summary_cache[cache_key]

    text = _format_messages(messages)
    message_count = len(messages)
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    runtime_tokens = None
    try:
        global completion_with_fallback_sync
        if completion_with_fallback_sync is None:
            from src.llm_runtime import completion_with_fallback_sync as _completion_with_fallback_sync

            completion_with_fallback_sync = _completion_with_fallback_sync

        if session_id:
            runtime_tokens = set_runtime_context(
                session_id,
                "high_risk",
                trust_principal=get_current_trust_principal(),
            )
        transport_messages = [{
                "role": "user",
                "content": (
                    "Summarize this conversation excerpt in one concise paragraph. "
                    "Focus on key topics, decisions, and any commitments made.\n\n"
                    f"{text[:8000]}"
                ),
            }]
        response = completion_with_fallback_sync(
            messages=transport_messages,
            temperature=0.3,
            max_tokens=200,
            runtime_path="context_window_summary",
            request_context=build_canonical_inference_context(
                "context_window_summary",
                payload=transport_messages,
                output_tokens=200,
                timeout_seconds=settings.agent_chat_timeout,
            ),
        )
        summary = response.choices[0].message.content.strip()
        log_background_task_event_sync(
            task_name="context_window_summary",
            session_id=session_id or None,
            outcome="succeeded",
            details={
                "range_key": range_key,
                "message_count": message_count,
                "summary_length": len(summary),
                "source_hash": text_hash,
                "runtime_path": "context_window_summary",
            },
        )
    except Exception:
        logger.warning("Failed to summarize middle section, using truncation fallback")
        summary = text[:500] + "\n[...earlier conversation truncated...]"
        log_background_task_event_sync(
            task_name="context_window_summary",
            session_id=session_id or None,
            outcome="degraded",
            details={
                "range_key": range_key,
                "message_count": message_count,
                "summary_length": len(summary),
                "source_hash": text_hash,
                "fallback": "truncation",
                "runtime_path": "context_window_summary",
            },
        )
    finally:
        if runtime_tokens is not None:
            reset_runtime_context(runtime_tokens)

    _summary_cache[cache_key] = summary
    # Keep cache bounded
    if len(_summary_cache) > 50:
        oldest = next(iter(_summary_cache))
        del _summary_cache[oldest]

    return summary


def _classify_block_kind(msg: dict[str, Any]) -> ContextBlockKind:
    role = str(msg.get("role") or "user").lower()
    if role == "tool_call" or (role == "assistant" and bool(msg.get("tool_calls"))):
        return ContextBlockKind.TOOL_CALL
    if role in ("tool", "tool_result"):
        return ContextBlockKind.TOOL_RESULT
    if role == "assistant":
        return ContextBlockKind.ASSISTANT
    if role == "step":
        return ContextBlockKind.STEP
    if role == "error":
        return ContextBlockKind.ERROR
    if role == "system":
        return ContextBlockKind.SYSTEM
    return ContextBlockKind.USER


def _bound_graph_summary(graph_summary: str, max_tokens: int) -> str:
    """Trim graph summary line-by-line to fit within `max_tokens`, or return empty."""
    if not graph_summary or max_tokens <= 0:
        return ""
    lines = graph_summary.splitlines()
    if len(lines) < 2:
        return ""
    kept = [lines[0]]
    for line in lines[1:]:
        candidate = "\n".join([*kept, line])
        if _count_tokens(candidate) > max_tokens:
            break
        kept.append(line)
    if len(kept) < 2:
        return ""
    return "\n".join(kept)


def _turn_block_from_message(msg: dict[str, Any], turn_index: int) -> ContextTurnBlock:
    role = str(msg.get("role") or "unknown")
    content = str(msg.get("content") or "")
    formatted = f"{role.capitalize()}: {content}"
    raw_id = msg.get("id")
    msg_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None
    raw_tool = msg.get("tool_used") or msg.get("tool_name")
    tool_name = str(raw_tool).strip() if raw_tool is not None and str(raw_tool).strip() else None
    return ContextTurnBlock(
        kind=_classify_block_kind(msg),
        content=content,
        token_count=_count_tokens(formatted),
        turn_index=turn_index,
        message_id=msg_id,
        role=role,
        tool_name=tool_name,
    )


def build_structured_context_window(
    messages: list[dict[str, Any]],
    token_budget: int | None = None,
    keep_recent: int | None = None,
    keep_first: int | None = None,
    session_id: str = "",
    *,
    use_llm_summary: bool = False,
    compaction_step: int | None = None,
) -> StructuredContextWindow:
    """Build a structured, token-accounted context window with native Self-Context.

    By default (`use_llm_summary=False`), this is 100% deterministic with zero LLM
    calls: older turns beyond the active window are losslessly folded into
    `FoldedSpan` blocks referencing exact turn indices and message IDs in the
    append-only session log, alongside the extracted `SessionContextGraph`.

    When `compaction_step` is > 1, the recent-window boundary aligns down to a
    multiple of `compaction_step` above `keep_first` so folded spans and the
    leading `prefix_digest` remain byte-stable across intermediate turns.
    """
    effective_budget = token_budget if token_budget is not None else settings.context_window_token_budget
    effective_keep_recent = max(0, int(keep_recent if keep_recent is not None else settings.context_window_keep_recent))
    effective_keep_first = max(0, int(keep_first if keep_first is not None else settings.context_window_keep_first))

    if compaction_step is not None and compaction_step > 1 and messages:
        total = len(messages)
        raw_recent_start = max(effective_keep_first, total - effective_keep_recent)
        foldable_count = max(0, raw_recent_start - effective_keep_first)
        aligned_foldable = (foldable_count // compaction_step) * compaction_step
        aligned_recent_start = effective_keep_first + aligned_foldable
        effective_keep_recent = max(effective_keep_recent, total - aligned_recent_start)

    state = build_session_context_state(
        messages,
        token_budget=effective_budget,
        keep_recent=effective_keep_recent,
        keep_first=effective_keep_first,
        token_counter=_count_tokens,
    )

    if not messages:
        return StructuredContextWindow(
            blocks=[],
            budget=ContextWindowBudget(
                estimated_tokens=0,
                budget_tokens=effective_budget,
                folded_turn_count=0,
                active_turn_count=0,
                total_turn_count=0,
                within_budget=True,
            ),
            graph=state.graph,
            folded_spans=[],
            rendered_text="",
            prefix_digest=hashlib.sha256(b"").hexdigest(),
        )

    blocks: list[ContextTurnBlock] = []
    graph_summary = state.graph.render_summary()

    if not state.folded_spans:
        if graph_summary:
            blocks.append(
                ContextTurnBlock(
                    kind=ContextBlockKind.CONTEXT_GRAPH,
                    content=graph_summary,
                    token_count=_count_tokens(graph_summary),
                )
            )
        for idx, msg in enumerate(messages):
            blocks.append(_turn_block_from_message(msg, idx))
        rendered_text = _format_messages(messages)
        estimated_tokens = _count_tokens(rendered_text)
        pinned_prefix_rendered = _format_messages(messages[:effective_keep_first]) if effective_keep_first > 0 else ""
        prefix_digest = hashlib.sha256(pinned_prefix_rendered.encode("utf-8")).hexdigest()
        logger.info(
            "Context window: %d messages, all kept (within %d token budget)",
            len(messages),
            effective_budget,
        )
        return StructuredContextWindow(
            blocks=blocks,
            budget=ContextWindowBudget(
                estimated_tokens=estimated_tokens,
                budget_tokens=effective_budget,
                folded_turn_count=0,
                active_turn_count=len(messages),
                total_turn_count=len(messages),
                within_budget=estimated_tokens <= effective_budget,
            ),
            graph=state.graph,
            folded_spans=[],
            rendered_text=rendered_text,
            prefix_digest=prefix_digest,
        )

    sorted_spans = sorted(
        state.folded_spans,
        key=lambda s: (s.start_turn_index, s.end_turn_index, s.span_id),
    )
    first_end = sorted_spans[0].start_turn_index
    last_end = sorted_spans[-1].end_turn_index
    first_slice = messages[:first_end]
    recent_slice = messages[last_end:]
    folded_turn_count = sum(s.turn_count for s in sorted_spans)

    for idx, msg in enumerate(first_slice):
        blocks.append(_turn_block_from_message(msg, idx))
    first_rendered = _format_messages(first_slice) if first_slice else ""
    recent_rendered = _format_messages(recent_slice) if recent_slice else ""

    folded_entries: list[tuple[FoldedSpan, str, str]] = []
    gap_rendered_parts: list[str] = []
    gap_blocks: list[ContextTurnBlock] = []
    cursor = first_end
    for span in sorted_spans:
        # Preserve any active turns sitting in a gap between non-contiguous folded spans.
        if span.start_turn_index > cursor:
            gap_slice = messages[cursor : span.start_turn_index]
            gap_rendered_parts.append(_format_messages(gap_slice))
            for offset, msg in enumerate(gap_slice):
                gap_blocks.append(_turn_block_from_message(msg, cursor + offset))
        middle_slice = messages[span.start_turn_index : span.end_turn_index]
        if use_llm_summary:
            range_key = f"{span.start_turn_index}-{span.end_turn_index}"
            summary_text = _summarize_middle(middle_slice, session_id, range_key)
            folded_rendered = f"[Summary of {len(middle_slice)} earlier messages (span {span.span_id}): {summary_text}]"
        else:
            summary_text = span.summary
            folded_rendered = f"[Folded span {span.span_id} ({span.turn_count} turns): {summary_text}]"
        folded_entries.append((span, summary_text, folded_rendered))
        cursor = max(cursor, span.end_turn_index)

    prefix_parts = [p for p in (first_rendered, *(entry[2] for entry in folded_entries)) if p]
    static_prefix_rendered = "\n".join(prefix_parts)
    prefix_digest = hashlib.sha256(static_prefix_rendered.encode("utf-8")).hexdigest()

    base_parts = [*prefix_parts, *gap_rendered_parts, *(p for p in (recent_rendered,) if p)]
    base_tokens = _count_tokens("\n".join(base_parts))
    max_graph_tokens = min(max(0, effective_budget - base_tokens), max(0, effective_budget // 4))
    bounded_graph_summary = _bound_graph_summary(graph_summary, max_graph_tokens)

    # Emit invariant prefix (pinned leading turns + deterministically ordered folded spans)
    # BEFORE volatile context graph and recent tail so compaction preserves prefix stability.
    parts: list[str] = []
    if first_rendered:
        parts.append(first_rendered)

    for span, summary_text, folded_rendered in folded_entries:
        blocks.append(
            ContextTurnBlock(
                kind=ContextBlockKind.FOLDED_SUMMARY,
                content=summary_text,
                token_count=_count_tokens(folded_rendered),
                span_id=span.span_id,
                folded_turn_count=span.turn_count,
            )
        )
        parts.append(folded_rendered)

    if gap_blocks:
        blocks.extend(gap_blocks)
        parts.extend(p for p in gap_rendered_parts if p)

    if bounded_graph_summary:
        blocks.append(
            ContextTurnBlock(
                kind=ContextBlockKind.CONTEXT_GRAPH,
                content=bounded_graph_summary,
                token_count=_count_tokens(bounded_graph_summary),
            )
        )
        parts.append(bounded_graph_summary)

    for offset, msg in enumerate(recent_slice):
        blocks.append(_turn_block_from_message(msg, last_end + offset))
    if recent_rendered:
        parts.append(recent_rendered)

    rendered_text = "\n".join(parts)
    estimated_tokens = _count_tokens(rendered_text)
    logger.info(
        "Context window: %d messages in, %d kept (%d first + %d recent), %d folded, %d result tokens",
        len(messages),
        len(first_slice) + len(recent_slice),
        len(first_slice),
        len(recent_slice),
        folded_turn_count,
        estimated_tokens,
    )
    return StructuredContextWindow(
        blocks=blocks,
        budget=ContextWindowBudget(
            estimated_tokens=estimated_tokens,
            budget_tokens=effective_budget,
            folded_turn_count=folded_turn_count,
            active_turn_count=len(first_slice) + len(gap_blocks) + len(recent_slice),
            total_turn_count=len(messages),
            within_budget=estimated_tokens <= effective_budget,
        ),
        graph=state.graph,
        folded_spans=sorted_spans,
        rendered_text=rendered_text,
        prefix_digest=prefix_digest,
    )


def build_context_window(
    messages: list[dict],
    token_budget: int | None = None,
    keep_recent: int | None = None,
    keep_first: int | None = None,
    session_id: str = "",
) -> str:
    """Build a token-aware context window from message history.

    Strategy:
    1. Always keep first `keep_first` messages (initial context)
    2. Always keep last `keep_recent` messages (recent conversation)
    3. If total fits in budget, return all
    4. Otherwise, fold and summarize the middle section alongside the SessionContextGraph

    When arguments are None, values are read from settings.
    """
    structured = build_structured_context_window(
        messages,
        token_budget=token_budget,
        keep_recent=keep_recent,
        keep_first=keep_first,
        session_id=session_id,
        use_llm_summary=True,
    )
    return structured.rendered_text


def requires_middle_summary(
    messages: list[dict],
    token_budget: int | None = None,
    keep_recent: int | None = None,
    keep_first: int | None = None,
) -> bool:
    token_budget = token_budget if token_budget is not None else settings.context_window_token_budget
    keep_recent = keep_recent if keep_recent is not None else settings.context_window_keep_recent
    keep_first = keep_first if keep_first is not None else settings.context_window_keep_first

    if not messages:
        return False

    if _count_tokens(_format_messages(messages)) <= token_budget:
        return False

    n = len(messages)
    middle = messages[keep_first:max(keep_first, n - keep_recent)]
    return bool(middle)

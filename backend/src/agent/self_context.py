"""Deterministic native Self-Context: SessionContextGraph and lossless history folding.

Pure, zero-LLM, zero-I/O extraction of active working context nodes (goals, tasks,
decisions, constraints, artifact references) and lossless folding/unfolding of older
conversation turns against the append-only session message log.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from collections.abc import Callable, Sequence
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

_MAX_GRAPH_NODES = 40
_MAX_NODE_SUMMARY_CHARS = 180
_MAX_SPAN_PREVIEW_CHARS = 160
_MAX_LINE_SCAN_CHARS = 512
_MAX_CONTENT_SCAN_CHARS = 4096
_SPAN_ID_RE = re.compile(r"^span:(\d+)-(\d+):([0-9a-f]{12})$")
_GRAPH_EXCLUDED_ROLES = frozenset({"step", "error", "system", "tool", "tool_result"})


class ContextNodeKind(StrEnum):
    """Typed node categories tracked in a session's working context graph."""

    GOAL = "goal"
    TASK = "task"
    DECISION = "decision"
    CONSTRAINT = "constraint"
    ARTIFACT_REF = "artifact_ref"


class ContextGraphNode(BaseModel):
    """A single structured working-context node extracted from session turns."""

    node_id: str
    kind: ContextNodeKind
    summary: str
    source_turn_index: int
    source_message_id: str | None = None
    source_role: str = "user"


class SessionContextGraph(BaseModel):
    """Structured graph of active working context for a session."""

    nodes: list[ContextGraphNode] = Field(default_factory=list)

    def by_kind(self, kind: ContextNodeKind) -> list[ContextGraphNode]:
        return [node for node in self.nodes if node.kind == kind]

    def render_summary(self) -> str:
        if not self.nodes:
            return ""
        lines = ["[Session Context Graph]"]
        for node in self.nodes:
            lines.append(f"- ({node.kind.value}) {node.summary} [turn {node.source_turn_index}]")
        return "\n".join(lines)


class FoldedSpan(BaseModel):
    """Lossless pointer to a contiguous range of folded turns in the append-only log."""

    span_id: str
    start_turn_index: int
    end_turn_index: int
    message_ids: list[str] = Field(default_factory=list)
    turn_count: int
    original_tokens: int
    folded_tokens: int
    summary: str
    extracted_node_ids: list[str] = Field(default_factory=list)


class SessionContextState(BaseModel):
    """Complete deterministic self-context state for a session."""

    graph: SessionContextGraph = Field(default_factory=SessionContextGraph)
    folded_spans: list[FoldedSpan] = Field(default_factory=list)
    active_turn_indices: list[int] = Field(default_factory=list)
    token_budget: int
    estimated_tokens: int
    active_turn_count: int
    folded_turn_count: int
    total_turn_count: int


_EXTRACTION_RULES: tuple[tuple[ContextNodeKind, re.Pattern[str]], ...] = (
    (
        ContextNodeKind.GOAL,
        re.compile(
            r"(?:^|\b)(?:goal|objective|aim|target)\s*[:\-]\s*(.+)|"
            r"\b(?:our goal is|my goal is|we want to|i want to build|trying to achieve)\s+(.+)",
            re.IGNORECASE,
        ),
    ),
    (
        ContextNodeKind.CONSTRAINT,
        re.compile(
            r"(?:^|\b)(?:constraint|requirement|invariant|rule)\s*[:\-]\s*(.+)|"
            r"\b(?:must not|do not touch|never\s+\w+|fail[- ]closed|zero\s+llm|zero\s+mutations?)\b.*",
            re.IGNORECASE,
        ),
    ),
    (
        ContextNodeKind.DECISION,
        re.compile(
            r"(?:^|\b)(?:decision|decided|agreed)\s*[:\-]\s*(.+)|"
            r"\b(?:we decided to|let's go with|we will use|agreed to|chose to)\s+(.+)",
            re.IGNORECASE,
        ),
    ),
    (
        ContextNodeKind.TASK,
        re.compile(
            r"(?:^|\b)(?:task|todo|next step|action item)\s*[:\-]\s*(.+)|"
            r"^\s*-\s*\[\s*\]\s*(.+)|"
            r"\b(?:please implement|need to implement|need to fix|let's add)\s+(.+)",
            re.IGNORECASE,
        ),
    ),
)

_ARTIFACT_REF_RE = re.compile(
    r"`([A-Za-z0-9._/\-]{3,120}\.(?:py|ts|tsx|js|jsx|rs|md|json|yaml|yml|toml|sql|sh))`"
    r"|\b((?:backend|frontend|packages|seraph-rs|docs|scripts)/[A-Za-z0-9._/\-]{1,120}\.[A-Za-z0-9]{1,8})\b"
    r"|(?<![A-Za-z0-9_])(#[1-9]\d{1,6})\b"
)


def _default_count_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def _message_id(message: dict[str, Any], turn_index: int) -> str:
    raw = message.get("id")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    return f"turn:{turn_index}"


def _format_single_message(message: dict[str, Any]) -> str:
    role = str(message.get("role") or "unknown").capitalize()
    content = str(message.get("content") or "")
    return f"{role}: {content}"


def _truncate(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)].rstrip() + "..."


def _make_node_id(kind: ContextNodeKind, normalized_summary: str) -> str:
    digest = hashlib.sha256(f"{kind.value}:{normalized_summary}".encode("utf-8")).hexdigest()[:12]
    return f"{kind.value}:{digest}"


def _compute_span_id(
    start_turn_index: int,
    end_turn_index: int,
    span_messages: Sequence[dict[str, Any]],
) -> str:
    """Compute a tamper-evident span ID over exact turn range and (id, role, content)."""
    canonical_turns = [
        {
            "id": _message_id(msg, idx),
            "role": str(msg.get("role") or ""),
            "content": str(msg.get("content") or ""),
        }
        for idx, msg in enumerate(span_messages, start=start_turn_index)
    ]
    payload = json.dumps(
        {
            "start": start_turn_index,
            "end": end_turn_index,
            "turns": canonical_turns,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
    return f"span:{start_turn_index}-{end_turn_index}:{digest}"


def extract_context_graph(messages: Sequence[dict[str, Any]]) -> SessionContextGraph:
    """Deterministically extract active working context nodes from session messages.

    Excludes non-conversational roles (`step`, `error`, `system`), prioritizes
    semantic nodes (`GOAL`, `CONSTRAINT`, `DECISION`, `TASK`) over `ARTIFACT_REF`,
    and retains the newest entries when capping at `_MAX_GRAPH_NODES`.
    """
    semantic_nodes: list[ContextGraphNode] = []
    artifact_nodes: list[ContextGraphNode] = []
    seen: set[tuple[ContextNodeKind, str]] = set()

    def _add_node(
        kind: ContextNodeKind,
        raw_summary: str,
        turn_index: int,
        message_id: str | None,
        role: str,
    ) -> None:
        summary = _truncate(raw_summary, _MAX_NODE_SUMMARY_CHARS)
        if not summary:
            return
        norm_key = summary.lower()
        dedup_key = (kind, norm_key)
        if dedup_key in seen:
            return
        seen.add(dedup_key)
        node = ContextGraphNode(
            node_id=_make_node_id(kind, norm_key),
            kind=kind,
            summary=summary,
            source_turn_index=turn_index,
            source_message_id=message_id,
            source_role=role,
        )
        if kind == ContextNodeKind.ARTIFACT_REF:
            artifact_nodes.append(node)
        else:
            semantic_nodes.append(node)

    for turn_index, message in enumerate(messages):
        role = str(message.get("role") or "unknown")
        if role.lower() in _GRAPH_EXCLUDED_ROLES:
            continue
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        bounded_content = content[:_MAX_CONTENT_SCAN_CHARS]
        raw_id = message.get("id")
        msg_id = str(raw_id).strip() if raw_id is not None and str(raw_id).strip() else None

        for raw_line in bounded_content.splitlines():
            line = raw_line.strip()[:_MAX_LINE_SCAN_CHARS]
            if not line:
                continue
            for kind, pattern in _EXTRACTION_RULES:
                match = pattern.search(line)
                if match:
                    captured = next((g for g in match.groups() if g and g.strip()), None)
                    _add_node(kind, captured or line, turn_index, msg_id, role)
                    break

        for ref_match in _ARTIFACT_REF_RE.finditer(bounded_content):
            ref = next((g for g in ref_match.groups() if g and g.strip()), None)
            if ref:
                _add_node(ContextNodeKind.ARTIFACT_REF, ref, turn_index, msg_id, role)

    if len(semantic_nodes) >= _MAX_GRAPH_NODES:
        selected = semantic_nodes[-_MAX_GRAPH_NODES:]
    else:
        remaining = _MAX_GRAPH_NODES - len(semantic_nodes)
        selected = semantic_nodes + (artifact_nodes[-remaining:] if remaining > 0 else [])

    selected.sort(key=lambda n: (n.source_turn_index, n.kind.value, n.node_id))
    return SessionContextGraph(nodes=selected)


def _summarize_folded_span_deterministic(
    span_messages: Sequence[dict[str, Any]],
    start_turn_index: int,
    end_turn_index: int,
    span_nodes: Sequence[ContextGraphNode],
) -> str:
    role_counts: dict[str, int] = {}
    for msg in span_messages:
        role = str(msg.get("role") or "unknown").lower()
        role_counts[role] = role_counts.get(role, 0) + 1
    roles_part = ", ".join(f"{count} {role}" for role, count in sorted(role_counts.items()))

    segments = [
        f"Folded turns {start_turn_index}..{end_turn_index - 1} ({len(span_messages)} turns: {roles_part})."
    ]
    if span_nodes:
        highlights = "; ".join(f"{n.kind.value}: {n.summary}" for n in span_nodes[:4])
        segments.append(f"Key context: {highlights}.")
    else:
        first_preview = _truncate(str(span_messages[0].get("content") or ""), _MAX_SPAN_PREVIEW_CHARS)
        if first_preview:
            segments.append(f"Starts with: {first_preview}")
        if len(span_messages) > 1:
            last_preview = _truncate(str(span_messages[-1].get("content") or ""), _MAX_SPAN_PREVIEW_CHARS)
            if last_preview:
                segments.append(f"Ends with: {last_preview}")
    return " ".join(segments)


def build_session_context_state(
    messages: Sequence[dict[str, Any]],
    *,
    token_budget: int = 16000,
    keep_recent: int = 20,
    keep_first: int = 2,
    token_counter: Callable[[str], int] | None = None,
) -> SessionContextState:
    """Build deterministic SessionContextGraph and lossless FoldedSpans.

    Never modifies or deletes any message from `messages`. When total tokens exceed
    `token_budget`, older middle turns outside `[0:keep_first]` and `[n-keep_recent:n]`
    are folded into lossless `FoldedSpan` records referencing exact turn indices and
    message IDs.
    """
    counter = token_counter or _default_count_tokens
    effective_budget = max(1, int(token_budget))
    effective_keep_first = max(0, int(keep_first))
    effective_keep_recent = max(0, int(keep_recent))

    total = len(messages)
    if total == 0:
        return SessionContextState(
            graph=SessionContextGraph(),
            folded_spans=[],
            active_turn_indices=[],
            token_budget=effective_budget,
            estimated_tokens=0,
            active_turn_count=0,
            folded_turn_count=0,
            total_turn_count=0,
        )

    graph = extract_context_graph(messages)
    formatted_turns = [_format_single_message(m) for m in messages]
    full_text = "\n".join(formatted_turns)
    full_tokens = counter(full_text)

    recent_start = max(effective_keep_first, total - effective_keep_recent)
    middle_start = min(effective_keep_first, total)
    middle_end = min(recent_start, total)

    if full_tokens <= effective_budget or middle_start >= middle_end:
        return SessionContextState(
            graph=graph,
            folded_spans=[],
            active_turn_indices=list(range(total)),
            token_budget=effective_budget,
            estimated_tokens=full_tokens,
            active_turn_count=total,
            folded_turn_count=0,
            total_turn_count=total,
        )

    middle_messages = messages[middle_start:middle_end]
    middle_ids = [_message_id(msg, idx) for idx, msg in enumerate(middle_messages, start=middle_start)]
    span_id = _compute_span_id(middle_start, middle_end, middle_messages)
    span_nodes = [
        node for node in graph.nodes if middle_start <= node.source_turn_index < middle_end
    ]
    span_summary = _summarize_folded_span_deterministic(
        middle_messages,
        middle_start,
        middle_end,
        span_nodes,
    )
    original_middle_tokens = counter("\n".join(formatted_turns[middle_start:middle_end]))
    folded_middle_tokens = counter(span_summary)

    folded_span = FoldedSpan(
        span_id=span_id,
        start_turn_index=middle_start,
        end_turn_index=middle_end,
        message_ids=middle_ids,
        turn_count=len(middle_messages),
        original_tokens=original_middle_tokens,
        folded_tokens=folded_middle_tokens,
        summary=span_summary,
        extracted_node_ids=[node.node_id for node in span_nodes],
    )

    active_indices = list(range(0, middle_start)) + list(range(middle_end, total))
    rendered_parts: list[str] = []
    if middle_start > 0:
        rendered_parts.append("\n".join(formatted_turns[:middle_start]))
    graph_text = graph.render_summary()
    if graph_text:
        rendered_parts.append(graph_text)
    rendered_parts.append(f"[Folded span {span_id}: {span_summary}]")
    if middle_end < total:
        rendered_parts.append("\n".join(formatted_turns[middle_end:]))
    estimated_tokens = counter("\n".join(rendered_parts))

    return SessionContextState(
        graph=graph,
        folded_spans=[folded_span],
        active_turn_indices=active_indices,
        token_budget=effective_budget,
        estimated_tokens=estimated_tokens,
        active_turn_count=len(active_indices),
        folded_turn_count=len(middle_messages),
        total_turn_count=total,
    )


def unfold_span(
    messages: Sequence[dict[str, Any]],
    span_id: str,
    *,
    spans: Sequence[FoldedSpan] | None = None,
) -> list[dict[str, Any]]:
    """Losslessly recover deep copies of the exact original turns for a `span_id`.

    Verifies the span range and canonical `(id, role, content)` digest against the
    append-only `messages` log so any tampering or out-of-range lookup fails closed
    with `KeyError`.
    """
    if spans is not None:
        matched_span = next((s for s in spans if s.span_id == span_id), None)
        if matched_span is None:
            raise KeyError(f"Unknown folded span_id: {span_id}")
        start = matched_span.start_turn_index
        end = matched_span.end_turn_index
    else:
        match = _SPAN_ID_RE.match(span_id)
        if not match:
            raise KeyError(f"Invalid folded span_id format: {span_id}")
        start = int(match.group(1))
        end = int(match.group(2))

    if start < 0 or end > len(messages) or start >= end:
        raise KeyError(f"Folded span_id out of bounds for message log: {span_id}")

    recovered = messages[start:end]
    expected_span_id = _compute_span_id(start, end, recovered)
    if expected_span_id != span_id:
        raise KeyError(f"Folded span_id digest mismatch: {span_id}")

    return [copy.deepcopy(dict(msg)) for msg in recovered]

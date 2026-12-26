"""Lossless, owner-scoped read tool to inspect and unfold folded context spans."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import re
from typing import Any

from smolagents import tool  # type: ignore[import-untyped]
from sqlalchemy import or_
from sqlmodel import col, select

from config.settings import settings
from src.agent.context_window import _count_tokens
from src.agent.self_context import build_session_context_state, unfold_span
from src.agent.session import (
    SessionNotFoundError,
    SessionOwnerMismatchError,
    session_manager,
)
from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.db.engine import get_session
from src.db.models import Message
from src.vault.redaction import (
    load_readonly_redaction_values,
    redact_text_with_values,
)

_HISTORY_ALLOWED_ROLES = ("user", "assistant")
_CONTEXT_STATE_ALLOWED_ROLES = ("user", "assistant", "tool", "tool_call", "tool_result")
_DEFAULT_MAX_CHARS = 8000
_MIN_MAX_CHARS = 500
_MAX_MAX_CHARS = 16000
_TRUNCATION_FOOTER = "\n[...span output capped at max_chars...]"
_SPAN_RANGE_RE = re.compile(r"^span:(\d+)-(\d+):[0-9a-f]{12}$")


def _run(coro: Any) -> Any:
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, coro).result()


def _clamp_max_chars(value: Any) -> int:
    try:
        parsed = int(value) if not isinstance(value, bool) else _DEFAULT_MAX_CHARS
    except (TypeError, ValueError):
        parsed = _DEFAULT_MAX_CHARS
    return max(_MIN_MAX_CHARS, min(parsed, _MAX_MAX_CHARS))


def _principal_scope() -> tuple[str | None, str | None]:
    principal = get_current_trust_principal()
    if principal is None:
        return None, None
    raw_pid = getattr(principal, "principal_id", None)
    raw_sid = getattr(principal, "operator_session_id", None)
    pid = str(raw_pid).strip() if raw_pid is not None else ""
    sid = str(raw_sid).strip() if raw_sid is not None else ""
    return (pid or None), (sid or None)


def _redact_messages(messages: list[dict[str, Any]], secret_values: list[str] | None) -> list[dict[str, Any]]:
    return [
        {
            **msg,
            "content": redact_text_with_values(
                str(msg.get("content") or ""),
                secret_values,
                fail_closed=True,
            ),
        }
        for msg in messages
    ]


def _fit_within_max_chars(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    suffix = "..."
    return text[: max(0, max_chars - len(suffix))].rstrip() + suffix


async def _load_recent_messages(
    db: Any,
    session_id: str,
    roles: tuple[str, ...],
    owner_principal_id: str | None,
    operator_session_id: str | None,
) -> list[dict[str, Any]]:
    stmt = (
        select(Message)
        .where(Message.session_id == session_id)
        .where(col(Message.role).in_(roles))
        .order_by(col(Message.created_at).desc())
        .limit(200)
    )
    if owner_principal_id is not None:
        stmt = stmt.where(
            or_(col(Message.owner_principal_id).is_(None), col(Message.owner_principal_id) == owner_principal_id)
        )
    else:
        stmt = stmt.where(col(Message.owner_principal_id).is_(None))
    if operator_session_id is not None:
        stmt = stmt.where(
            or_(col(Message.operator_session_id).is_(None), col(Message.operator_session_id) == operator_session_id)
        )
    result = await db.execute(stmt)
    rows = list(reversed(result.scalars().all()))
    return [
        {
            "id": m.id,
            "role": m.role,
            "content": m.content,
            "tool_used": m.tool_used,
            "step_number": m.step_number,
            "created_at": m.created_at.isoformat(),
        }
        for m in rows
    ]


async def _load_and_resolve(
    session_id: str,
    span_id: str,
    max_chars: int,
    owner_principal_id: str | None,
    operator_session_id: str | None,
) -> str:
    try:
        session = await session_manager.get_for_ingress(
            session_id,
            owner_principal_id=owner_principal_id,
        )
    except SessionNotFoundError:
        return "Error: active session not found."
    except SessionOwnerMismatchError:
        return "Error: access to this session's context spans is forbidden."

    if owner_principal_id is None and session.owner_principal_id is not None:
        return "Error: authenticated operator context is required to read owned session spans."

    async with get_session() as db:
        history_raw = await _load_recent_messages(
            db,
            session_id,
            _HISTORY_ALLOWED_ROLES,
            owner_principal_id,
            operator_session_id,
        )
        context_state_raw = await _load_recent_messages(
            db,
            session_id,
            _CONTEXT_STATE_ALLOWED_ROLES,
            owner_principal_id,
            operator_session_id,
        )
        secret_values = await load_readonly_redaction_values(db)

    def _compute() -> str:
        if not span_id:
            state = build_session_context_state(
                history_raw,
                token_budget=settings.context_window_token_budget,
                keep_recent=settings.context_window_keep_recent,
                keep_first=settings.context_window_keep_first,
                token_counter=_count_tokens,
            )
            if not state.folded_spans:
                return "No folded context spans are currently active for this session."
            lines = [f"Folded context spans ({len(state.folded_spans)}):"]
            for span in state.folded_spans:
                safe_summary = redact_text_with_values(span.summary, secret_values, fail_closed=True)
                savings = max(0, span.original_tokens - span.folded_tokens)
                lines.append(
                    f"- {span.span_id} | turns {span.start_turn_index}..{span.end_turn_index - 1} "
                    f"({span.turn_count} turns, saves {savings} tokens: "
                    f"{span.original_tokens}->{span.folded_tokens}): {safe_summary}"
                )
            return _fit_within_max_chars("\n".join(lines), max_chars)

        # Verify against exact history_raw first (matches get_history_text / build_context_window),
        # then redacted variants matching GET /api/sessions/{id}/context-state.
        redacted_history = _redact_messages(history_raw, secret_values)
        redacted_context_state = _redact_messages(context_state_raw, secret_values)
        recovered: list[dict[str, Any]] | None = None
        for candidate in (history_raw, redacted_history, redacted_context_state, context_state_raw):
            try:
                recovered = unfold_span(candidate, span_id)
                break
            except KeyError:
                continue

        if recovered is None:
            return f"Error: unknown or tampered folded span_id '{span_id}'."

        match = _SPAN_RANGE_RE.match(span_id)
        start_index = int(match.group(1)) if match else 0

        header = f"Unfolded span {span_id} ({len(recovered)} turn(s)):"
        budget_for_body = max_chars - len(_TRUNCATION_FOOTER)
        lines = [header]
        used = len(header)
        truncated = False
        for offset, msg in enumerate(recovered):
            safe_role = redact_text_with_values(
                str(msg.get("role") or "unknown").capitalize(),
                secret_values,
                fail_closed=True,
            )
            safe_content = redact_text_with_values(
                str(msg.get("content") or ""),
                secret_values,
                fail_closed=True,
            )
            entry = f"[turn {start_index + offset}] {safe_role}: {safe_content}"
            if used + 1 + len(entry) > budget_for_body:
                marker = "... [truncated]"
                remaining = budget_for_body - used - 1 - len(marker)
                if remaining > 24:
                    lines.append(entry[:remaining].rstrip() + marker)
                truncated = True
                break
            lines.append(entry)
            used += 1 + len(entry)

        output = "\n".join(lines)
        if truncated:
            output = output + _TRUNCATION_FOOTER
        return _fit_within_max_chars(output, max_chars)

    return await asyncio.to_thread(_compute)


@tool
def unfold_context_span(span_id: str = "", max_chars: int = _DEFAULT_MAX_CHARS) -> str:
    """List folded context spans or losslessly unfold a specific folded span from the current session.

    Use this when a conversation history summary banner shows `(span span:...)` and you
    need the exact earlier messages without guessing. Pass an empty `span_id` to list
    available folded spans.

    Args:
        span_id: Exact folded span identifier (e.g. `span:2-15:abc123def456`), or empty to list spans.
        max_chars: Maximum characters to return (clamped to 500-16000, default 8000).

    Returns:
        Formatted redacted index of folded spans or unfolded original turns.
    """
    session_id = str(get_current_session_id() or "").strip()
    if not session_id:
        return "Error: unfold_context_span requires an active session context."
    clamped = _clamp_max_chars(max_chars)
    clean_span_id = str(span_id or "").strip()
    owner_principal_id, operator_session_id = _principal_scope()
    return str(
        _run(
            _load_and_resolve(
                session_id,
                clean_span_id,
                clamped,
                owner_principal_id,
                operator_session_id,
            )
        )
    )

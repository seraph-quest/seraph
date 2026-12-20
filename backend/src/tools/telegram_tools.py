"""Telegram status and approval-gated outbound queueing tools."""

from __future__ import annotations

import json
import uuid

from smolagents import tool  # type: ignore[import-untyped]

from src.db import engine as db_engine
from src.extensions.telegram_transport import (
    TELEGRAM_MAX_TEXT_CHARS,
    TelegramTransportError,
    default_telegram_transport,
)
from src.tools._personal_ops_auth import (
    ToolOutcomeStatus,
    assert_live_operator_session,
    require_operator_context,
    run_async,
)

_RECENT_OUTBOX_LIMIT = 5


async def _status_async() -> str:
    context = require_operator_context("telegram_status")
    async with db_engine.get_session() as db:
        await assert_live_operator_session(db, context, "telegram_status")
    try:
        state = await default_telegram_transport.status(
            owner_principal_id=context.principal_id,
            operator_session_id=context.operator_session_id,
        )
        outbox_rows = await default_telegram_transport.list_outbox(
            owner_principal_id=context.principal_id,
            operator_session_id=context.operator_session_id,
            limit=_RECENT_OUTBOX_LIMIT,
        )
    except TelegramTransportError as exc:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "reason": exc.code,
                "message": str(exc),
            },
            ensure_ascii=False,
        )

    consent_raw = state.get("consent")
    consent_summary = (
        {
            key: {
                "configured": bool(entry.get("configured", False)),
                "state": entry.get("state"),
                "expires_at": entry.get("expires_at"),
            }
            for key, entry in consent_raw.items()
            if isinstance(entry, dict)
        }
        if isinstance(consent_raw, dict)
        else {}
    )
    recent_outbox = [
        {
            "id": row.get("id"),
            "status": row.get("status"),
            "kind": row.get("kind"),
            "created_at": row.get("created_at"),
        }
        for row in outbox_rows
    ]
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "configured": bool(state.get("configured", False)),
            "pairing_state": state.get("pairing_state"),
            "pairing_expires_at": state.get("pairing_expires_at"),
            "token_configured": bool(state.get("token_configured", False)),
            "transport_mode": state.get("transport_mode"),
            "live_transport": bool(state.get("live_transport", False)),
            "polling_enabled": bool(state.get("polling_enabled", False)),
            "consent": consent_summary,
            "recent_outbox": recent_outbox,
        },
        ensure_ascii=False,
    )


async def _queue_message_async(content: str, idempotency_key: str) -> str:
    context = require_operator_context("telegram_queue_message")
    clean_content = content.strip()
    if not clean_content or len(clean_content) > TELEGRAM_MAX_TEXT_CHARS:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "reason": "invalid_text",
                "message": f"Message content must be 1-{TELEGRAM_MAX_TEXT_CHARS} characters.",
            },
            ensure_ascii=False,
        )
    key = idempotency_key.strip() or f"chat_telegram:{uuid.uuid4().hex}"
    try:
        queued = await default_telegram_transport.enqueue_outbound(
            clean_content,
            owner_principal_id=context.principal_id,
            operator_session_id=context.operator_session_id,
            idempotency_key=key,
        )
    except TelegramTransportError as exc:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "reason": exc.code,
                "message": str(exc),
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "outbox_id": queued.get("id"),
            "outbox_status": queued.get("status"),
            "idempotency_key": queued.get("idempotency_key", key),
            "message": "Outbound Telegram message queued (requires active pairing and delivery step).",
        },
        ensure_ascii=False,
    )


@tool
def telegram_status() -> str:
    """Inspect Telegram pairing, consent, transport mode, and recent outbox states (read-only, no secrets)."""
    return run_async(_status_async())


@tool
def telegram_queue_message(content: str, idempotency_key: str = "") -> str:
    """Queue an outbound Telegram message for the paired operator chat. Always requires explicit operator approval.

    Args:
        content: Plain-text message content to enqueue.
        idempotency_key: Optional caller-supplied idempotency key for safe retries.
    """
    return run_async(_queue_message_async(str(content or ""), str(idempotency_key or "")))

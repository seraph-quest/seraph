"""Two-step live Telegram bot setup, pairing, polling loop, and test send.

Token and setup metadata (``bot_username``, one-time ``pairing_code`` with
15-minute expiry) are stored in the encrypted Vault so no schema migration is
required and zero plaintext secrets enter logs or API responses.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from sqlmodel import col, select

from src.db import engine as db_engine
from src.db.models import TelegramTransportState
from src.extensions.telegram_approval_callbacks import (
    handle_approval_callback,
    is_approval_callback_data,
)
from src.extensions.telegram_bot_http import LiveTelegramHTTPTransport
from src.extensions.telegram_transport import (
    TELEGRAM_TOKEN_SECRET_PREFIX,
    TELEGRAM_UNATTENDED_CONSENT_TTL,
    TelegramTransportAdapter,
    TelegramTransportError,
)
from src.utils.background import track_task
from src.utils.clock import get_clock
from src.vault.repository import vault_repository

logger = logging.getLogger(__name__)

TELEGRAM_BOT_META_PREFIX = "telegram.bot.meta:"
_DEFAULT_POLL_INTERVAL_SECONDS = 3.0
_POLL_TIMEOUT_SECONDS = 25.0
_PAIRING_CODE_TTL = timedelta(minutes=15)
_BOT_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,64}$")

ChatReplyHandler = Callable[[str, str], Awaitable[str | None]]

_LIVE_STATE: dict[str, Any] = {
    "poll_task": None,
    "stop_event": None,
    "chat_reply_handler": None,
}


def _meta_secret_ref(owner_principal_id: str) -> str:
    digest = hashlib.sha256(owner_principal_id.encode("utf-8")).hexdigest()
    return f"{TELEGRAM_BOT_META_PREFIX}{digest}"


def _token_secret_ref(owner_principal_id: str) -> str:
    digest = hashlib.sha256(owner_principal_id.encode("utf-8")).hexdigest()
    return f"{TELEGRAM_TOKEN_SECRET_PREFIX}{digest}"


def _now() -> datetime:
    return get_clock().now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def set_chat_reply_handler(handler: ChatReplyHandler | None) -> None:
    """Install the optional inbound-message -> assistant-reply callback."""
    _LIVE_STATE["chat_reply_handler"] = handler


async def _load_meta(owner_principal_id: str) -> dict[str, Any]:
    raw = await vault_repository.get(_meta_secret_ref(owner_principal_id))
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


async def _save_meta(owner_principal_id: str, meta: dict[str, Any]) -> None:
    await vault_repository.store(
        _meta_secret_ref(owner_principal_id),
        json.dumps(meta, sort_keys=True),
        description="Telegram bot username and pending pairing metadata",
    )


def _live_transport_for(adapter: TelegramTransportAdapter) -> Any:
    if getattr(adapter.transport, "live_transport", False) is True:
        return adapter.transport
    if getattr(adapter.transport, "intercepted", False) is True and callable(
        getattr(adapter.transport, "get_me", None)
    ):
        return adapter.transport
    live = LiveTelegramHTTPTransport()
    adapter.transport = live
    return live


def _positive_int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


async def _pairing_is_current(
    adapter: TelegramTransportAdapter,
    *,
    pairing_id: str,
    owner_principal_id: str,
    expected_states: frozenset[str],
) -> bool:
    async with db_engine.get_session() as db:
        row = await adapter._state(db)
        if row is None or row.revoked_at is not None:
            return False
        if row.owner_principal_id != owner_principal_id:
            return False
        if row.pairing_id != pairing_id or row.pairing_state not in expected_states:
            return False
        return True


async def configure_bot_token(
    adapter: TelegramTransportAdapter,
    *,
    owner_principal_id: str,
    operator_session_id: str,
    bot_token: str,
    transport_override: Any | None = None,
) -> dict[str, Any]:
    """Step 1: verify ``bot_token`` via ``getMe``, store in Vault, return deep link."""
    cleaned_token = str(bot_token or "").strip()
    if not cleaned_token:
        raise TelegramTransportError("telegram_token_invalid", "Bot token is required")

    # Verify singleton ownership BEFORE touching Vault or replacing transport.
    async with adapter._lock:
        async with db_engine.get_session() as db:
            existing = await db.execute(
                select(TelegramTransportState).where(col(TelegramTransportState.id) == "telegram")
            )
            current_row = existing.scalar_one_or_none()
            if current_row is not None and current_row.owner_principal_id not in (None, owner_principal_id):
                raise TelegramTransportError(
                    "telegram_authority_mismatch",
                    "Telegram pairing belongs to another operator",
                )

    if transport_override is not None:
        transport = transport_override
    else:
        transport = _live_transport_for(adapter)

    getter = getattr(transport, "get_me", None)
    if not callable(getter):
        raise TelegramTransportError(
            "telegram_transport_unavailable",
            "Configured Telegram transport does not support getMe",
        )
    try:
        me = await asyncio.wait_for(getter(token=cleaned_token), timeout=15.0)
    except ValueError:
        raise TelegramTransportError("telegram_token_invalid", "Invalid Telegram bot token format") from None
    except TelegramTransportError:
        raise
    except Exception:
        raise TelegramTransportError("telegram_get_me_failed", "Could not verify bot token with Telegram") from None

    if not isinstance(me, dict) or me.get("ok") is not True or not isinstance(me.get("result"), dict):
        raise TelegramTransportError("telegram_token_rejected", "Telegram rejected the provided bot token")
    bot_info = me["result"]
    bot_username = str(bot_info.get("username") or "").strip().lstrip("@")
    if not _BOT_USERNAME_RE.match(bot_username):
        raise TelegramTransportError("telegram_bot_username_missing", "Bot account has an invalid or missing username")

    token_ref = _token_secret_ref(owner_principal_id)
    pairing_code = secrets.token_hex(12)
    current = _now()
    pairing_code_expires_at = current + _PAIRING_CODE_TTL
    pairing_id = f"telegram-setup:{uuid.uuid4().hex}"

    async with adapter._lock:
        async with db_engine.get_session() as db:
            result = await db.execute(
                select(TelegramTransportState).where(col(TelegramTransportState.id) == "telegram")
            )
            existing_row = result.scalar_one_or_none()
            if existing_row is not None and existing_row.owner_principal_id not in (None, owner_principal_id):
                raise TelegramTransportError(
                    "telegram_authority_mismatch",
                    "Telegram pairing belongs to another operator",
                )
        await vault_repository.store(
            token_ref,
            cleaned_token,
            description="Operator-configured live Telegram bot token",
        )
        await _save_meta(
            owner_principal_id,
            {
                "bot_username": bot_username,
                "pairing_code": pairing_code,
                "pairing_code_expires_at": pairing_code_expires_at.isoformat(),
                "pairing_id": pairing_id,
                "configured_at": current.isoformat(),
            },
        )
        async with db_engine.get_session() as db:
            result = await db.execute(
                select(TelegramTransportState).where(col(TelegramTransportState.id) == "telegram")
            )
            existing_row = result.scalar_one_or_none()
            if existing_row is not None and existing_row.owner_principal_id not in (None, owner_principal_id):
                raise TelegramTransportError(
                    "telegram_authority_mismatch",
                    "Telegram pairing belongs to another operator",
                )
            values = {
                "owner_principal_id": owner_principal_id,
                "operator_session_id": operator_session_id,
                "operator_id": None,
                "chat_id": None,
                "pairing_id": pairing_id,
                "pairing_state": "awaiting_start",
                "pairing_expires_at": pairing_code_expires_at,
                "token_secret_ref": token_ref,
                "token_fingerprint": hashlib.sha256(cleaned_token.encode("utf-8")).hexdigest(),
                "transit_consent_reference": None,
                "transit_consent_expires_at": None,
                "model_consent_reference": None,
                "model_consent_expires_at": None,
                "cursor": 0,
                "sequence": 0,
                "rate_events_json": "[]",
                "revoked_at": None,
                "last_update_at": None,
                "last_error": None,
                "updated_at": current,
            }
            if existing_row is None:
                db.add(TelegramTransportState(id="telegram", **values))
            else:
                for key, value in values.items():
                    setattr(existing_row, key, value)
                db.add(existing_row)
            await db.flush()

    if transport_override is not None:
        adapter.transport = transport_override
    adapter._clear_unattended_ready()
    return {
        "configured": False,
        "pairing_state": "awaiting_start",
        "bot_username": bot_username,
        "pairing_code": pairing_code,
        "deep_link": f"https://t.me/{bot_username}?start={pairing_code}",
        "pairing_code_expires_at": pairing_code_expires_at.isoformat(),
        "transport_mode": "live_http" if getattr(transport, "live_transport", False) else "injected_recording",
        "live_transport": bool(getattr(transport, "live_transport", False)),
    }


async def read_bot_setup_status(
    adapter: TelegramTransportAdapter,
    *,
    owner_principal_id: str,
) -> dict[str, Any]:
    """Return non-secret setup metadata for UI display (username, pending deep link)."""
    async with db_engine.get_session() as db:
        row = await adapter._state(db)
        if row is not None and row.owner_principal_id not in (None, owner_principal_id):
            return {}
        pairing_state = row.pairing_state if row is not None else None
        pairing_id = row.pairing_id if row is not None else None
    meta = await _load_meta(owner_principal_id)
    bot_username = str(meta.get("bot_username") or "").strip()
    if not _BOT_USERNAME_RE.match(bot_username):
        return {}
    extra: dict[str, Any] = {"bot_username": bot_username}
    pairing_code = str(meta.get("pairing_code") or "").strip()
    meta_pairing_id = str(meta.get("pairing_id") or "").strip()
    if pairing_state == "awaiting_start" and pairing_code and meta_pairing_id == pairing_id:
        extra["pairing_code"] = pairing_code
        extra["deep_link"] = f"https://t.me/{bot_username}?start={pairing_code}"
    return extra


async def _try_complete_start_pairing(
    adapter: TelegramTransportAdapter,
    *,
    owner_principal_id: str,
    pairing_id: str,
    token: str,
    item: dict[str, Any],
) -> dict[str, Any] | None:
    message = item.get("message")
    if not isinstance(message, dict):
        return None
    text = str(message.get("text") or "").strip()
    if not text.startswith("/start"):
        return None
    parts = text.split(None, 1)
    provided_code = parts[1].strip() if len(parts) == 2 else ""
    if not provided_code:
        return None
    meta = await _load_meta(owner_principal_id)
    expected_code = str(meta.get("pairing_code") or "").strip()
    meta_pairing_id = str(meta.get("pairing_id") or "").strip()
    if not expected_code or meta_pairing_id != pairing_id:
        return {"status": "blocked", "reason_code": "telegram_pairing_code_mismatch"}
    raw_expiry = meta.get("pairing_code_expires_at")
    if isinstance(raw_expiry, str) and raw_expiry.strip():
        try:
            exp_dt = _aware(datetime.fromisoformat(raw_expiry.replace("Z", "+00:00")))
        except ValueError:
            exp_dt = None
        if exp_dt is None or exp_dt <= _now():
            return {"status": "blocked", "reason_code": "telegram_pairing_code_expired"}
    if not hmac.compare_digest(provided_code, expected_code):
        return {"status": "blocked", "reason_code": "telegram_pairing_code_mismatch"}
    sender = message.get("from")
    chat = message.get("chat")
    if not isinstance(sender, dict) or not isinstance(chat, dict):
        return {"status": "blocked", "reason_code": "invalid_pairing_sender"}
    sender_id = _positive_int_or_none(sender.get("id"))
    chat_id = _positive_int_or_none(chat.get("id"))
    if sender_id is None:
        return {"status": "blocked", "reason_code": "invalid_operator_id"}
    if chat_id is None:
        return {"status": "blocked", "reason_code": "invalid_chat_id"}

    current = _now()
    consent_ref = f"telegram-consent:telegram_transit:{uuid.uuid4().hex}"
    consent_exp = current + TELEGRAM_UNATTENDED_CONSENT_TTL
    async with adapter._lock:
        async with db_engine.get_session() as db:
            db_row = await adapter._state(db)
            if (
                db_row is None
                or db_row.owner_principal_id != owner_principal_id
                or db_row.pairing_id != pairing_id
                or db_row.pairing_state != "awaiting_start"
                or db_row.revoked_at is not None
            ):
                return {"status": "blocked", "reason_code": "telegram_pairing_changed"}
            db_row.operator_id = sender_id
            db_row.chat_id = chat_id
            db_row.pairing_state = "active"
            db_row.pairing_expires_at = None
            db_row.transit_consent_reference = consent_ref
            db_row.transit_consent_expires_at = consent_exp
            db_row.last_update_at = current
            db_row.last_error = None
            db_row.updated_at = current
            db.add(db_row)
            await db.flush()

    meta.pop("pairing_code", None)
    meta.pop("pairing_code_expires_at", None)
    meta["paired_at"] = current.isoformat()
    await _save_meta(owner_principal_id, meta)
    adapter._set_unattended_ready(consent_expires=consent_exp, pairing_expires=None)

    sender_fn = getattr(adapter.transport, "send_message", None)
    if callable(sender_fn):
        try:
            await asyncio.wait_for(
                sender_fn(
                    token=token,
                    chat_id=chat_id,
                    text="Connected to Seraph. You can receive daily briefings and message Seraph here.",
                    idempotency_key=f"telegram-paired:{uuid.uuid4().hex}",
                ),
                timeout=15.0,
            )
        except Exception:
            logger.warning("Failed to send Telegram pairing confirmation")
    return {
        "status": "accepted",
        "reason_code": "telegram_paired",
        "chat_id": chat_id,
        "operator_id": sender_id,
    }


async def poll_once(
    adapter: TelegramTransportAdapter,
    *,
    timeout_seconds: float = 0.0,
    limit: int = 20,
    expected_owner_principal_id: str | None = None,
) -> dict[str, Any]:
    """Run one serialized, bounded poll cycle fenced on ``pairing_id``."""
    async with adapter._poll_lock:
        async with db_engine.get_session() as db:
            row = await adapter._state(db)
            if row is None or row.revoked_at is not None or row.pairing_state not in {"awaiting_start", "active"}:
                return {"status": "idle", "updates_processed": 0}
            if not row.token_secret_ref or not row.owner_principal_id or not row.pairing_id:
                return {"status": "idle", "updates_processed": 0}
            if expected_owner_principal_id is not None and row.owner_principal_id != expected_owner_principal_id:
                raise TelegramTransportError(
                    "telegram_authority_mismatch",
                    "Telegram pairing belongs to another operator",
                )
            owner = row.owner_principal_id
            pairing_id = row.pairing_id
            token_ref = row.token_secret_ref
            cursor_before = int(row.cursor or 0)
            pairing_state = row.pairing_state
            expected_operator_id = row.operator_id
            expected_chat_id = row.chat_id

        token = await vault_repository.get(token_ref)
        if not token:
            adapter._clear_unattended_ready()
            return {"status": "blocked", "reason_code": "telegram_token_unavailable", "updates_processed": 0}

        getter = getattr(adapter.transport, "get_updates", None)
        if not callable(getter):
            return {"status": "blocked", "reason_code": "telegram_transport_unavailable", "updates_processed": 0}

        try:
            response = await asyncio.wait_for(
                getter(
                    token=token,
                    offset=cursor_before + 1,
                    timeout_seconds=timeout_seconds,
                    limit=limit,
                ),
                timeout=max(5.0, float(timeout_seconds) + 10.0),
            )
        except TelegramTransportError:
            raise
        except TimeoutError:
            return {"status": "blocked", "reason_code": "telegram_poll_timeout", "updates_processed": 0}
        except Exception:
            raise TelegramTransportError("telegram_poll_failed", "Telegram polling failed") from None

        items = adapter._poll_items(response)
        results: list[dict[str, Any]] = []
        max_update_id = cursor_before

        for item in items:
            if not isinstance(item, dict):
                results.append({"status": "blocked", "reason_code": "invalid_update"})
                continue
            try:
                update_id = adapter._poll_update_id(item)
            except TelegramTransportError as exc:
                results.append({"status": "blocked", "reason_code": exc.code})
                continue
            max_update_id = max(max_update_id, update_id)

            if not await _pairing_is_current(
                adapter,
                pairing_id=pairing_id,
                owner_principal_id=owner,
                expected_states=frozenset({"awaiting_start", "active"}),
            ):
                results.append({"update_id": update_id, "status": "blocked", "reason_code": "telegram_pairing_changed"})
                break

            if pairing_state == "awaiting_start":
                outcome = await _try_complete_start_pairing(
                    adapter,
                    owner_principal_id=owner,
                    pairing_id=pairing_id,
                    token=token,
                    item=item,
                )
                results.append(outcome or {"update_id": update_id, "status": "ignored"})
                if outcome and outcome.get("status") == "accepted":
                    pairing_state = "active"
                    expected_chat_id = outcome.get("chat_id")
                    expected_operator_id = outcome.get("operator_id")
                continue

            query = item.get("callback_query")
            if isinstance(query, dict) and is_approval_callback_data(query.get("data")):
                sender = query.get("from")
                msg_obj = query.get("message")
                msg_chat = msg_obj.get("chat") if isinstance(msg_obj, dict) else None
                sender_id = _positive_int_or_none(sender.get("id")) if isinstance(sender, dict) else None
                chat_id = _positive_int_or_none(msg_chat.get("id")) if isinstance(msg_chat, dict) else None
                if sender_id is None or chat_id is None:
                    results.append({"update_id": update_id, "status": "blocked", "reason_code": "telegram_callback_invalid"})
                    continue
                outcome = await handle_approval_callback(
                    item,
                    owner_principal_id=owner,
                    operator_id=sender_id,
                    chat_id=chat_id,
                    expected_operator_id=expected_operator_id,
                    expected_chat_id=expected_chat_id,
                    expected_pairing_id=pairing_id,
                )
                ack = getattr(adapter.transport, "answer_callback_query", None)
                if callable(ack) and isinstance(query.get("id"), str):
                    try:
                        await asyncio.wait_for(ack(token=token, callback_query_id=query["id"]), timeout=10.0)
                    except Exception:
                        logger.warning("Failed to ack Telegram approval callback")
                results.append({"update_id": update_id, **outcome})
                continue

            msg = item.get("message")
            if not isinstance(msg, dict):
                results.append({"update_id": update_id, "status": "ignored", "reason_code": "unsupported_update"})
                continue
            sender = msg.get("from")
            chat = msg.get("chat")
            sender_id = _positive_int_or_none(sender.get("id")) if isinstance(sender, dict) else None
            chat_id = _positive_int_or_none(chat.get("id")) if isinstance(chat, dict) else None
            if sender_id is None or chat_id is None:
                results.append({"update_id": update_id, "status": "blocked", "reason_code": "invalid_update_identity"})
                continue
            if expected_operator_id != sender_id or expected_chat_id != chat_id:
                results.append({"update_id": update_id, "status": "blocked", "reason_code": "telegram_identity_not_allowlisted"})
                continue

            text = str(msg.get("text") or "").strip() if isinstance(msg.get("text"), str) else ""
            if text and not text.startswith("/task ") and not text.startswith("/start"):
                handler = _LIVE_STATE.get("chat_reply_handler")
                if callable(handler):
                    try:
                        reply_text = await handler(owner, text)
                    except Exception:
                        logger.warning("Telegram chat reply handler failed")
                        reply_text = None
                    if reply_text:
                        await adapter.send_proactive_message(
                            content=str(reply_text)[:4096],
                            idempotency_key=f"telegram-reply:{pairing_id}:{update_id}",
                            expected_owner_principal_id=owner,
                        )
                        results.append({"update_id": update_id, "status": "accepted", "reason_code": "reply_sent"})
                        continue

            results.append({"update_id": update_id, "status": "accepted", "reason_code": "observed"})

        if max_update_id > cursor_before:
            async with adapter._lock:
                async with db_engine.get_session() as db:
                    db_row = await adapter._state(db)
                    if (
                        db_row is not None
                        and db_row.owner_principal_id == owner
                        and db_row.pairing_id == pairing_id
                        and db_row.revoked_at is None
                    ):
                        db_row.cursor = max(int(db_row.cursor or 0), max_update_id)
                        db_row.last_update_at = _now()
                        db_row.updated_at = _now()
                        db.add(db_row)
                        await db.flush()

        return {
            "status": "accepted" if results else "idle",
            "cursor_before": cursor_before,
            "cursor_after": max_update_id,
            "updates_processed": len(results),
            "updates": results,
        }


async def send_test_message(
    adapter: TelegramTransportAdapter,
    *,
    owner_principal_id: str,
    operator_session_id: str,
) -> dict[str, Any]:
    del operator_session_id
    async with db_engine.get_session() as db:
        row = await adapter._state(db)
        if row is None or row.owner_principal_id != owner_principal_id or row.pairing_state != "active":
            raise TelegramTransportError("telegram_pairing_not_active", "Telegram is not paired yet")
    return await adapter.send_proactive_message(
        content="Seraph test message: Telegram delivery is working.",
        idempotency_key=f"telegram-test:{uuid.uuid4().hex}",
        expected_owner_principal_id=owner_principal_id,
    )


async def _polling_loop(adapter: TelegramTransportAdapter, stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await poll_once(adapter, timeout_seconds=0.0, limit=20)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Telegram polling loop iteration failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=_DEFAULT_POLL_INTERVAL_SECONDS)
        except TimeoutError:
            continue


def start_polling_loop(adapter: TelegramTransportAdapter) -> None:
    """Start the background polling task once (no-op if already running)."""
    existing = _LIVE_STATE.get("poll_task")
    if isinstance(existing, asyncio.Task) and not existing.done():
        return
    stop_event = asyncio.Event()
    _LIVE_STATE["stop_event"] = stop_event
    _LIVE_STATE["poll_task"] = track_task(
        _polling_loop(adapter, stop_event),
        name="telegram-live-polling",
    )


async def stop_polling_loop() -> None:
    stop_event = _LIVE_STATE.get("stop_event")
    if isinstance(stop_event, asyncio.Event):
        stop_event.set()
    task = _LIVE_STATE.get("poll_task")
    if isinstance(task, asyncio.Task) and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    _LIVE_STATE["poll_task"] = None
    _LIVE_STATE["stop_event"] = None

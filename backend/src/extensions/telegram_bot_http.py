"""Fixed HTTPS Telegram Bot API client for live operator-configured transport.

All requests are pinned strictly to ``https://api.telegram.org`` with
``trust_env=False``, ``follow_redirects=False``, ``verify=True``, bounded
response reads, and per-call token redaction filters on httpx/httpcore loggers.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from src.extensions.telegram_document_transport import _TokenRedactingFilter
from src.utils.http_body import closing_body

TELEGRAM_API_ORIGIN = "https://api.telegram.org"
_TOKEN_PATTERN = re.compile(r"^[0-9]+:[A-Za-z0-9_-]{20,256}$")
_SMALL_RESPONSE_MAX_BYTES = 64 * 1024
_UPDATES_RESPONSE_MAX_BYTES = 1024 * 1024
_REDACTED_LOGGERS = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
)


def _validate_bot_token(token: str) -> str:
    cleaned = str(token or "").strip()
    if not _TOKEN_PATTERN.match(cleaned):
        raise ValueError("telegram_token_format_invalid")
    return cleaned


def _attach_token_filters(token: str) -> list[tuple[logging.Logger, logging.Filter]]:
    attached: list[tuple[logging.Logger, logging.Filter]] = []
    for name in _REDACTED_LOGGERS:
        target = logging.getLogger(name)
        filt = _TokenRedactingFilter(token)
        target.addFilter(filt)
        attached.append((target, filt))
    return attached


def _detach_token_filters(attached: list[tuple[logging.Logger, logging.Filter]]) -> None:
    for target, filt in attached:
        target.removeFilter(filt)


class LiveTelegramHTTPTransport:
    """Real Telegram Bot API adapter with injectable httpx transport for tests."""

    intercepted: bool = False
    live_transport: bool = True

    def __init__(self, *, http_transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http_transport = http_transport

    async def _post_json(
        self,
        *,
        token: str,
        method: str,
        payload: dict[str, Any],
        timeout_seconds: float,
        max_bytes: int,
    ) -> tuple[int, dict[str, Any] | None]:
        from src.extensions.telegram_transport import TelegramTransportError

        validated = _validate_bot_token(token)
        url = f"{TELEGRAM_API_ORIGIN}/bot{validated}/{method}"
        filters = _attach_token_filters(validated)
        try:
            async with httpx.AsyncClient(
                transport=self._http_transport,
                trust_env=False,
                follow_redirects=False,
                verify=True,
                timeout=timeout_seconds,
            ) as client:
                async with client.stream("POST", url, json=payload) as response:
                    status_code = int(response.status_code)
                    body = bytearray()
                    async with closing_body(response.aiter_bytes(65536)) as chunks:
                        async for chunk in chunks:
                            if len(body) + len(chunk) > max_bytes:
                                return 502, None
                            body.extend(chunk)
            if not body:
                return status_code, None
            decoded = json.loads(body)
            return status_code, decoded if isinstance(decoded, dict) else None
        except (httpx.HTTPError, OSError, TimeoutError, json.JSONDecodeError, ValueError):
            # Never propagate raw transport exceptions that could embed the bot token URL.
            raise TelegramTransportError("telegram_http_failed", "Telegram Bot API request failed") from None
        finally:
            _detach_token_filters(filters)

    async def get_me(self, *, token: str, timeout_seconds: float = 15.0) -> dict[str, Any]:
        status_code, body = await self._post_json(
            token=token,
            method="getMe",
            payload={},
            timeout_seconds=timeout_seconds,
            max_bytes=_SMALL_RESPONSE_MAX_BYTES,
        )
        if status_code != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            return {"ok": False, "status_code": status_code, "error_code": status_code, "result": None}
        result = body.get("result")
        if not isinstance(result, dict):
            return {"ok": False, "status_code": 502, "error_code": 502, "result": None}
        return {
            "ok": True,
            "status_code": 200,
            "result": {
                "id": result.get("id"),
                "username": str(result.get("username") or "").strip(),
                "first_name": str(result.get("first_name") or "").strip(),
                "is_bot": bool(result.get("is_bot", False)),
            },
        }

    async def get_updates(
        self,
        *,
        token: str,
        offset: int,
        timeout_seconds: float,
        limit: int,
    ) -> dict[str, Any]:
        poll_timeout = max(0, min(int(timeout_seconds), 50))
        status_code, body = await self._post_json(
            token=token,
            method="getUpdates",
            payload={
                "offset": int(offset),
                "timeout": poll_timeout,
                "limit": max(1, min(int(limit), 100)),
                "allowed_updates": ["message", "callback_query"],
            },
            timeout_seconds=float(poll_timeout) + 10.0,
            max_bytes=_UPDATES_RESPONSE_MAX_BYTES,
        )
        if status_code != 200 or not isinstance(body, dict) or body.get("ok") is not True:
            return {"ok": False, "status_code": status_code, "error_code": status_code, "result": []}
        result = body.get("result")
        return {
            "ok": True,
            "status_code": 200,
            "result": result if isinstance(result, list) else [],
        }

    async def send_message(
        self,
        *,
        token: str,
        chat_id: int,
        text: str,
        idempotency_key: str,
        reply_markup: dict[str, Any] | None = None,
        timeout_seconds: float = 15.0,
    ) -> dict[str, Any]:
        del idempotency_key  # Bot API has no header-level idempotency key; ledger enforces single-send.
        payload: dict[str, Any] = {
            "chat_id": int(chat_id),
            "text": text[:4096],
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        status_code, body = await self._post_json(
            token=token,
            method="sendMessage",
            payload=payload,
            timeout_seconds=timeout_seconds,
            max_bytes=_SMALL_RESPONSE_MAX_BYTES,
        )
        message_id: str | int | None = None
        if isinstance(body, dict) and body.get("ok") is True and isinstance(body.get("result"), dict):
            raw_id = body["result"].get("message_id")
            if isinstance(raw_id, (int, str)) and not isinstance(raw_id, bool):
                message_id = raw_id
        elif status_code == 200:
            # Telegram returned HTTP 200 with ok=false or malformed payload.
            status_code = 502
        return {"status_code": status_code, "message_id": message_id}

    async def answer_callback_query(
        self,
        *,
        token: str,
        callback_query_id: str,
        text: str | None = None,
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"callback_query_id": str(callback_query_id)}
        if text:
            payload["text"] = str(text)[:200]
        status_code, body = await self._post_json(
            token=token,
            method="answerCallbackQuery",
            payload=payload,
            timeout_seconds=timeout_seconds,
            max_bytes=_SMALL_RESPONSE_MAX_BYTES,
        )
        ok = status_code == 200 and isinstance(body, dict) and body.get("ok") is True
        return {"status_code": status_code if ok or status_code != 200 else 502, "ok": ok}

    async def send_voice(
        self,
        *,
        token: str,
        chat_id: int,
        attachment: dict[str, Any],
        caption: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        del token, chat_id, attachment, caption, idempotency_key
        return {"status_code": 501, "message_id": None}

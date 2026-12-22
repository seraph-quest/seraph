"""Phase 2 regression tests: live Telegram Bot API HTTP adapter, 2-step pairing, deny-only callbacks, and safety checks."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio

from config.settings import settings
from src.approval.repository import approval_decision_digest
from src.db.models import ApprovalRequest, OperatorSession
from src.extensions.telegram_approval_callbacks import (
    build_approval_reply_markup,
    handle_approval_callback,
)
from src.extensions.telegram_bot_http import LiveTelegramHTTPTransport
from src.extensions.telegram_live_service import (
    configure_bot_token,
    poll_once,
    send_test_message,
    set_chat_reply_handler,
)
from src.extensions.telegram_transport import TelegramTransportAdapter, TelegramTransportError

_VALID_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_12345"


@pytest_asyncio.fixture(autouse=True)
async def _seed_operator_session(async_db):
    now = datetime.now(timezone.utc)
    async with async_db() as db:
        db.add(
            OperatorSession(
                id="tg-live-sess-1",
                principal_id="operator:root:tg-live",
                token_hash="tg-live-token-hash",
                idle_expires_at=now + timedelta(hours=1),
                absolute_expires_at=now + timedelta(hours=1),
            )
        )


def _mock_bot_http(routes: dict[str, tuple[int, dict]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.telegram.org"
        method = request.url.path.rsplit("/", 1)[-1]
        status, payload = routes.get(method, (200, {"ok": True, "result": []}))
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_live_http_transport_methods_error_codes_and_redaction():
    transport = LiveTelegramHTTPTransport(
        http_transport=_mock_bot_http({
            "getMe": (200, {"ok": True, "result": {"id": 99, "username": "seraph_test_bot", "first_name": "Seraph", "is_bot": True}}),
            "getUpdates": (401, {"ok": False, "error_code": 401, "description": "Unauthorized"}),
            "sendMessage": (200, {"ok": True, "result": {"message_id": 42}}),
            "answerCallbackQuery": (200, {"ok": True, "result": True}),
        })
    )
    me = await transport.get_me(token=_VALID_TOKEN)
    assert me["ok"] is True
    assert me["result"]["username"] == "seraph_test_bot"

    updates = await transport.get_updates(token=_VALID_TOKEN, offset=1, timeout_seconds=0, limit=10)
    assert updates["ok"] is False
    assert updates["error_code"] == 401

    sent = await transport.send_message(token=_VALID_TOKEN, chat_id=77, text="hi", idempotency_key="k1")
    assert sent == {"status_code": 200, "message_id": 42}

    acked = await transport.answer_callback_query(token=_VALID_TOKEN, callback_query_id="cb-1")
    assert acked["ok"] is True

    voice = await transport.send_voice(token=_VALID_TOKEN, chat_id=77, attachment={}, caption="", idempotency_key="k2")
    assert voice["status_code"] == 501

    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed contacting {request.url}")

    redacting_transport = LiveTelegramHTTPTransport(http_transport=httpx.MockTransport(_boom))
    with pytest.raises(TelegramTransportError) as exc_info:
        await redacting_transport.get_me(token=_VALID_TOKEN)
    assert _VALID_TOKEN not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


@pytest.mark.asyncio
async def test_two_step_pairing_unattended_send_owner_fence_and_poison_pill(async_db, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_secret", "tg-live-test-secret")
    sent_messages: list[dict] = []
    next_updates: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 99, "username": "seraph_live_bot", "is_bot": True}})
        if method == "sendMessage":
            body = json.loads(request.content.decode("utf-8"))
            sent_messages.append(body)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(sent_messages)}})
        if method == "getUpdates":
            batch = list(next_updates)
            next_updates.clear()
            return httpx.Response(200, json={"ok": True, "result": batch})
        return httpx.Response(200, json={"ok": True, "result": True})

    live_transport = LiveTelegramHTTPTransport(http_transport=httpx.MockTransport(handler))
    adapter = TelegramTransportAdapter(transport=live_transport)

    setup = await configure_bot_token(
        adapter,
        owner_principal_id="operator:root:tg-live",
        operator_session_id="tg-live-sess-1",
        bot_token=_VALID_TOKEN,
    )
    assert setup["pairing_state"] == "awaiting_start"
    assert setup["deep_link"].startswith("https://t.me/seraph_live_bot?start=")

    # Different operator cannot overwrite singleton bot token.
    with pytest.raises(TelegramTransportError) as cross_err:
        await configure_bot_token(
            adapter,
            owner_principal_id="operator:root:intruder",
            operator_session_id="intruder-sess",
            bot_token=_VALID_TOKEN,
        )
    assert cross_err.value.code == "telegram_authority_mismatch"

    # Valid /start pairs and same-batch text message sees updated operator_id.
    async def fake_reply(owner: str, text: str) -> str:
        return f"Echo for {owner}: {text}"

    set_chat_reply_handler(fake_reply)
    next_updates.extend([
        {
            "update_id": 1,
            "message": {"message_id": 10, "from": {"id": 555}, "chat": {"id": 777}, "text": f"/start {setup['pairing_code']}"},
        },
        {
            "update_id": 2,
            "message": {"message_id": 11, "from": {"id": 555}, "chat": {"id": 777}, "text": "ping"},
        },
        {
            "update_id": 3,
            "callback_query": {"id": "bad", "from": "not-a-dict", "data": "appr:x:deny:000000000000"},
        },
    ])
    poll = await poll_once(adapter, expected_owner_principal_id="operator:root:tg-live")
    assert poll["updates"][0]["reason_code"] == "telegram_paired"
    assert poll["updates"][1]["reason_code"] == "reply_sent"
    assert poll["updates"][2]["status"] == "blocked"
    assert poll["cursor_after"] == 3
    assert adapter.is_ready_for_unattended_delivery() is True

    # Cross-owner proactive send must fail closed.
    with pytest.raises(TelegramTransportError) as owner_err:
        await adapter.send_proactive_message(
            content="cross owner",
            idempotency_key="cross-1",
            expected_owner_principal_id="operator:root:other",
        )
    assert owner_err.value.code == "telegram_authority_mismatch"

    test_res = await send_test_message(
        adapter,
        owner_principal_id="operator:root:tg-live",
        operator_session_id="tg-live-sess-1",
    )
    assert test_res["status"] == "delivered"

    # Revoke blocks unattended delivery immediately.
    await adapter.revoke(
        owner_principal_id="operator:root:tg-live",
        operator_session_id="tg-live-sess-1",
    )
    assert adapter.is_ready_for_unattended_delivery() is False


@pytest.mark.asyncio
async def test_telegram_approval_callback_is_deny_only_and_authenticated(async_db):
    now = datetime.now(timezone.utc)
    from src.db.models import TelegramTransportState

    async with async_db() as db:
        db.add(
            TelegramTransportState(
                id="telegram",
                owner_principal_id="operator:root:tg-live",
                operator_session_id="tg-live-sess-1",
                operator_id=555,
                chat_id=777,
                pairing_id="tg-pair-1",
                pairing_state="active",
                transit_consent_reference="consent-1",
                transit_consent_expires_at=now + timedelta(hours=1),
            )
        )
        db.add(
            ApprovalRequest(
                id="appr-test-1",
                session_id=None,
                tool_name="shell_execute",
                summary="Run check",
                status="pending",
                fingerprint="fp-shell-check-1",
                owner_principal_id="operator:root:tg-live",
                expires_at=now + timedelta(minutes=5),
            )
        )
    async with async_db() as db:
        stored = await db.get(ApprovalRequest, "appr-test-1")
        assert stored is not None
        digest = approval_decision_digest(stored)

    # Approve over Telegram must be blocked (cockpit-only).
    approve_blocked = await handle_approval_callback(
        {
            "callback_query": {
                "id": "q0",
                "from": {"id": 555},
                "message": {"chat": {"id": 777}},
                "data": f"appr:appr-test-1:approve:{digest[:12]}",
            }
        },
        owner_principal_id="operator:root:tg-live",
        operator_id=555,
        chat_id=777,
        expected_operator_id=555,
        expected_chat_id=777,
        expected_pairing_id="tg-pair-1",
    )
    assert approve_blocked["status"] == "blocked"
    assert approve_blocked["reason_code"] == "approval_approve_cockpit_only"

    # Deny with wrong digest must fail closed.
    wrong = await handle_approval_callback(
        {
            "callback_query": {
                "id": "q1",
                "from": {"id": 555},
                "message": {"chat": {"id": 777}},
                "data": "appr:appr-test-1:deny:000000000000",
            }
        },
        owner_principal_id="operator:root:tg-live",
        operator_id=555,
        chat_id=777,
        expected_operator_id=555,
        expected_chat_id=777,
        expected_pairing_id="tg-pair-1",
    )
    assert wrong["status"] == "blocked"
    assert wrong["reason_code"] == "approval_digest_mismatch"

    # Deny with matching digest and active authenticated owner succeeds.
    markup = build_approval_reply_markup("appr-test-1", digest)
    assert len(markup["inline_keyboard"][0]) == 1
    deny_data = markup["inline_keyboard"][0][0]["callback_data"]
    ok = await handle_approval_callback(
        {
            "callback_query": {
                "id": "q2",
                "from": {"id": 555},
                "message": {"chat": {"id": 777}},
                "data": deny_data,
            }
        },
        owner_principal_id="operator:root:tg-live",
        operator_id=555,
        chat_id=777,
        expected_operator_id=555,
        expected_chat_id=777,
        expected_pairing_id="tg-pair-1",
    )
    assert ok["status"] == "accepted"
    assert ok["decision"] == "denied"

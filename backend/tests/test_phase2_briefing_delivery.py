"""Phase 2 regression tests: offline briefing queuing, feedback non-poisoning, cross-owner isolation, and Telegram routing."""

from __future__ import annotations

from datetime import timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import update

from src.db import engine as db_engine
from src.db.models import GuardianIntervention
from src.extensions.channel_routing import route_runtime_status
from src.guardian.attention import AttentionSourceKind, build_attention_projection
from src.guardian.feedback import guardian_feedback_repository
from src.models.schemas import WSResponse
from src.observer.context import CurrentContext
from src.observer.delivery import deliver_or_queue
from src.security.trust_contract import PrincipalType, TrustPrincipal
from src.utils.clock import get_clock


def _ctx() -> CurrentContext:
    return CurrentContext(
        user_state="available",
        interruption_mode="balanced",
        active_project="seraph",
        attention_budget_remaining=5,
    )


@pytest.mark.asyncio
async def test_offline_failed_rows_with_no_transport_do_not_poison_scheduled_instability(async_db):
    now = get_clock().now(timezone.utc)
    for days_ago in (1, 2):
        row = await guardian_feedback_repository.create_intervention(
            session_id=None,
            message_type="proactive",
            intervention_type="advisory",
            urgency=3,
            content=f"Morning briefing missed {days_ago}d ago",
            reasoning="Scheduled morning briefing",
            is_scheduled=True,
            guardian_confidence="grounded",
            data_quality="good",
            user_state="available",
            interruption_mode="balanced",
            policy_action="act",
            policy_reason="scheduled_delivery",
            delivery_decision="deliver",
            latest_outcome="failed",
            transport=None,
        )
        async with db_engine.get_session() as db:
            await db.execute(
                update(GuardianIntervention)
                .where(GuardianIntervention.id == row.id)
                .values(updated_at=now - timedelta(days=days_ago))
            )

    signal = await guardian_feedback_repository.get_learning_signal(intervention_type="advisory")
    assert signal.scheduled_negative_days == 0


@pytest.mark.asyncio
async def test_scheduled_briefing_queues_offline_instead_of_marking_failed(async_db):
    ctx = _ctx()
    mock_cm = MagicMock()
    mock_cm.get_context.return_value = ctx
    mock_cm.is_daemon_connected.return_value = False
    mock_ws = MagicMock()
    mock_ws.active_count = 0
    mock_iq = MagicMock()
    mock_iq.enqueue = AsyncMock()
    mock_tg = MagicMock()
    mock_tg.is_ready_for_unattended_delivery.return_value = False

    msg = WSResponse(
        type="proactive",
        content="Good morning: 2 tasks due today.",
        intervention_type="advisory",
        urgency=3,
        reasoning="Scheduled morning briefing",
    )
    with (
        patch("src.observer.manager.context_manager", mock_cm),
        patch("src.scheduler.connection_manager.ws_manager", mock_ws),
        patch("src.observer.insight_queue.insight_queue", mock_iq),
        patch("src.extensions.telegram_transport.default_telegram_transport", mock_tg),
        patch("src.observer.delivery._route_transport_order", return_value=({
            "route": "scheduled_delivery",
            "primary_transport": "native_notification",
            "fallback_transport": "websocket",
            "configured_order": ["native_notification", "websocket"],
            "status": "unavailable",
            "summary": "No transport available",
            "failure_reason": "daemon_offline+waiting_for_browser",
            "repair_hint": None,
            "transports": [],
        }, [])),
    ):
        await deliver_or_queue(msg, is_scheduled=True)

    mock_iq.enqueue.assert_awaited_once()
    intervention = await guardian_feedback_repository.get(msg.intervention_id)
    assert intervention is not None
    assert intervention.latest_outcome == "queued_offline"
    assert intervention.transport is None


@pytest.mark.asyncio
async def test_scheduled_briefing_delivers_via_telegram_when_ready(async_db):
    ctx = _ctx()
    mock_cm = MagicMock()
    mock_cm.get_context.return_value = ctx
    mock_cm.is_daemon_connected.return_value = False
    mock_ws = MagicMock()
    mock_ws.active_count = 0
    mock_iq = MagicMock()
    mock_iq.enqueue = AsyncMock()
    mock_tg = MagicMock()
    mock_tg.is_ready_for_unattended_delivery.return_value = True
    mock_tg.send_proactive_message = AsyncMock(return_value={"status": "delivered", "response_code": 200})

    from src.approval.runtime import reset_runtime_context, set_runtime_context

    msg = WSResponse(
        type="proactive",
        content="Good morning via Telegram.",
        intervention_type="advisory",
        urgency=3,
        reasoning="Scheduled morning briefing",
    )
    principal = TrustPrincipal(
        principal_id="operator:root:briefing-test",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        revoked=False,
        grants=frozenset(),
    )
    tokens = set_runtime_context("sess-briefing-1", "balanced", trust_principal=principal)
    try:
        with (
            patch("src.observer.manager.context_manager", mock_cm),
            patch("src.scheduler.connection_manager.ws_manager", mock_ws),
            patch("src.observer.insight_queue.insight_queue", mock_iq),
            patch("src.extensions.telegram_transport.default_telegram_transport", mock_tg),
            patch("src.observer.delivery._route_transport_order", return_value=({
                "route": "scheduled_delivery",
                "primary_transport": "telegram",
                "fallback_transport": "websocket",
                "configured_order": ["telegram", "websocket"],
                "status": "ready",
                "summary": "Scheduled delivery will use Telegram.",
                "failure_reason": None,
                "repair_hint": None,
                "transports": [],
            }, ["telegram"])),
        ):
            await deliver_or_queue(msg, is_scheduled=True)
    finally:
        reset_runtime_context(tokens)

    mock_tg.send_proactive_message.assert_awaited_once()
    mock_iq.enqueue.assert_not_awaited()
    intervention = await guardian_feedback_repository.get(msg.intervention_id)
    assert intervention is not None
    assert intervention.latest_outcome == "delivered"
    assert intervention.transport == "telegram"


def test_channel_routing_includes_telegram_availability():
    payload = {
        "channel_routing": {
            "bindings": {
                "scheduled_delivery": {
                    "primary_transport": "telegram",
                    "fallback_transport": "websocket",
                }
            }
        }
    }
    _, offline = route_runtime_status(
        payload,
        route="scheduled_delivery",
        active_transports={"telegram", "websocket"},
        websocket_connection_count=0,
        daemon_connected=False,
        telegram_available=False,
    )
    assert offline["delivery_order"] == []
    assert offline["status"] == "unavailable"

    _, ready = route_runtime_status(
        payload,
        route="scheduled_delivery",
        active_transports={"telegram", "websocket"},
        websocket_connection_count=0,
        daemon_connected=False,
        telegram_available=True,
    )
    assert ready["delivery_order"] == ["telegram"]
    assert ready["status"] == "ready"


@pytest.mark.asyncio
async def test_attention_projection_surfaces_own_missed_briefings_and_hides_others(async_db):
    own_row = await guardian_feedback_repository.create_intervention(
        session_id=None,
        message_type="proactive",
        intervention_type="advisory",
        urgency=3,
        content="Own missed morning summary content",
        reasoning="Scheduled morning briefing",
        is_scheduled=True,
        guardian_confidence="grounded",
        data_quality="good",
        user_state="available",
        interruption_mode="balanced",
        policy_action="act",
        policy_reason="scheduled_delivery",
        delivery_decision="deliver",
        latest_outcome="queued_offline",
        transport=None,
    )
    other_row = await guardian_feedback_repository.create_intervention(
        session_id=None,
        message_type="proactive",
        intervention_type="advisory",
        urgency=3,
        content="Other operator secret briefing",
        reasoning="Other briefing",
        is_scheduled=True,
        guardian_confidence="grounded",
        data_quality="good",
        user_state="available",
        interruption_mode="balanced",
        policy_action="act",
        policy_reason="scheduled_delivery",
        delivery_decision="deliver",
        latest_outcome="queued_offline",
        transport=None,
    )
    async with db_engine.get_session() as db:
        await db.execute(
            update(GuardianIntervention)
            .where(GuardianIntervention.id == own_row.id)
            .values(owner_principal_id="operator:root:briefing-test")
        )
        await db.execute(
            update(GuardianIntervention)
            .where(GuardianIntervention.id == other_row.id)
            .values(owner_principal_id="operator:root:other-user")
        )

    principal = TrustPrincipal(
        principal_id="operator:root:briefing-test",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        revoked=False,
        grants=frozenset(),
    )
    operator = MagicMock(principal=principal, session_id="sess-briefing-1", operator_identity_id=None)
    result = await build_attention_projection(operator=operator, limit=20)
    ids = {item["id"] for item in result["items"] if item["source_kind"] == AttentionSourceKind.SCHEDULED_BRIEFING.value}
    assert own_row.id in ids
    assert other_row.id not in ids


@pytest.mark.asyncio
async def test_scheduled_briefing_queues_offline_on_telegram_http_failed(async_db):
    from src.extensions.telegram_transport import TelegramTransportError

    ctx = _ctx()
    mock_cm = MagicMock()
    mock_cm.get_context.return_value = ctx
    mock_cm.is_daemon_connected.return_value = False
    mock_ws = MagicMock()
    mock_ws.active_count = 0
    mock_iq = MagicMock()
    mock_iq.enqueue = AsyncMock()
    mock_tg = MagicMock()
    mock_tg.is_ready_for_unattended_delivery.return_value = True
    mock_tg.send_proactive_message = AsyncMock(
        side_effect=TelegramTransportError("telegram_http_failed", "Telegram Bot API request failed")
    )

    from src.approval.runtime import reset_runtime_context, set_runtime_context

    msg = WSResponse(
        type="proactive",
        content="Morning briefing while API unreachable.",
        intervention_type="advisory",
        urgency=3,
        reasoning="Scheduled morning briefing",
    )
    principal = TrustPrincipal(
        principal_id="operator:root:briefing-test",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        revoked=False,
        grants=frozenset(),
    )
    tokens = set_runtime_context("sess-briefing-1", "balanced", trust_principal=principal)
    try:
        with (
            patch("src.observer.manager.context_manager", mock_cm),
            patch("src.scheduler.connection_manager.ws_manager", mock_ws),
            patch("src.observer.insight_queue.insight_queue", mock_iq),
            patch("src.extensions.telegram_transport.default_telegram_transport", mock_tg),
            patch("src.observer.delivery._route_transport_order", return_value=({
                "route": "scheduled_delivery",
                "primary_transport": "telegram",
                "fallback_transport": "websocket",
                "configured_order": ["telegram", "websocket"],
                "status": "ready",
                "summary": "Scheduled delivery will use Telegram.",
                "failure_reason": None,
                "repair_hint": None,
                "transports": [],
            }, ["telegram"])),
        ):
            await deliver_or_queue(msg, is_scheduled=True)
    finally:
        reset_runtime_context(tokens)

    mock_tg.send_proactive_message.assert_awaited_once()
    mock_iq.enqueue.assert_awaited_once()
    intervention = await guardian_feedback_repository.get(msg.intervention_id)
    assert intervention is not None
    assert intervention.latest_outcome == "queued_offline"

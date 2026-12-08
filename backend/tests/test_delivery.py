"""Tests for delivery coordinator — deliver_or_queue routing."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, MagicMock

import pytest
import pytest_asyncio

from config.settings import settings
from src.extensions.state import save_extension_state_payload
from src.audit.repository import audit_repository
from src.guardian.feedback import (
    GuardianLearningSignal,
    ScopedGuardianLearningResolution,
    guardian_feedback_repository,
)
from src.guardian.learning_evidence import (
    GuardianLearningAxisEvidence,
    learning_field_for_axis,
    neutral_axis_evidence,
    ordered_learning_axes,
)
from src.db.models import MemoryKind, Session
from src.memory.procedural import sync_learning_signal_memories
from src.memory.procedural_guidance import ProceduralMemoryGuidance
from src.memory.repository import memory_repository
from src.models.schemas import WSResponse
from src.observer.context import CurrentContext
from src.observer.delivery import _active_channel_adapters, deliver_or_queue, deliver_queued_bundle
from src.conversation.identity import ConversationIdentityError
from src.observer.intervention_policy import InterventionAction
from src.observer.native_notification_queue import native_notification_queue
from src.scheduler.connection_manager import BroadcastResult
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal


def _make_context(**overrides) -> CurrentContext:
    defaults = dict(
        user_state="available",
        interruption_mode="balanced",
        attention_budget_remaining=5,
    )
    defaults.update(overrides)
    return CurrentContext(**defaults)


@pytest_asyncio.fixture(autouse=True)
async def _delivery_database(async_db):
    """Give every delivery-path test the same bounded in-memory outbox."""
    yield async_db


@pytest.mark.asyncio
async def test_goal_bound_delivery_without_owner_is_rejected_before_transport():
    message = WSResponse(
        type="proactive",
        content="goal update",
        intervention_type="goal_update",
        urgency=3,
    )
    with pytest.raises(ConversationIdentityError) as exc:
        await deliver_or_queue(
            message,
            notification_budget={
                "goal_id": "goal-a",
                "budget_period_key": "2026-09-11",
                "budget_limit": 1,
            },
        )

    assert exc.value.code == "goal_owner_binding_missing"


def _patch_deps(
    ctx,
    *,
    use_actual_learning_signal: bool = False,
    persist_intervention: bool = False,
):
    """Patch the lazy-imported singletons at their source modules."""
    # ``async_db`` installs the test's own database as the default (#1222).
    # Keep persistence for those tests while making the small routing-only
    # tests independent of the operator's local database.
    import src.db.engine as db_engine
    from tests.support.db import CANONICAL_ENGINE

    if not persist_intervention and db_engine.engine is not CANONICAL_ENGINE:
        persist_intervention = True
    mock_cm = MagicMock()
    mock_cm.get_context.return_value = ctx
    mock_cm.is_daemon_connected.return_value = False
    mock_ws = MagicMock()
    mock_ws.active_count = 1
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(
        attempted_connections=1,
        delivered_connections=1,
        failed_connections=0,
    ))
    mock_iq = MagicMock()
    mock_iq.enqueue = AsyncMock()
    mock_iq.drain = AsyncMock(return_value=[])
    mock_iq.peek_all = AsyncMock(return_value=[])
    mock_iq.delete_many = AsyncMock(return_value=0)
    # Bound delivery now requires a server-owned runtime envelope.  Unit tests
    # that exercise policy/routing provide the same narrow service envelope as
    # the scheduler and a canonical session owner readback; production code
    # still fails closed when either is absent.
    test_principal = TrustPrincipal(
        principal_id="service:test-delivery",
        principal_type=PrincipalType.SERVICE,
        authenticated=True,
        grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
        job_id="test-delivery",
    )

    patches = [
        patch("src.observer.manager.context_manager", mock_cm),
        patch("src.scheduler.connection_manager.ws_manager", mock_ws),
        patch("src.observer.insight_queue.insight_queue", mock_iq),
        patch("src.observer.delivery._current_trust_principal", return_value=test_principal),
        patch(
            "src.agent.session.session_manager.get",
            new=AsyncMock(return_value=SimpleNamespace(owner_principal_id="operator:test-delivery")),
        ),
    ]
    if not persist_intervention:
        patches.extend(
            [
                patch("src.observer.delivery._create_intervention_record", AsyncMock(return_value=None)),
                patch("src.observer.delivery._update_intervention_outcome", AsyncMock()),
                patch(
                    "src.observer.delivery._active_channel_adapters",
                    return_value={"websocket", "native_notification"},
                ),
                patch("src.observer.delivery.log_observer_delivery_event", AsyncMock()),
            ]
        )
    if not use_actual_learning_signal and not persist_intervention:
        patches.append(
            patch(
                "src.guardian.feedback.guardian_feedback_repository.get_learning_signal",
                AsyncMock(
                    side_effect=lambda intervention_type, limit=12, **kwargs: GuardianLearningSignal.neutral(
                        intervention_type
                    )
                ),
            )
        )
        patches.append(
            patch(
                "src.guardian.feedback.guardian_feedback_repository.resolve_learning_signal",
                AsyncMock(
                    side_effect=lambda intervention_type, **kwargs: ScopedGuardianLearningResolution(
                        effective_signal=GuardianLearningSignal.neutral(intervention_type),
                        dominant_scope="global",
                        decisions=(),
                    )
                ),
            )
        )
        patches.append(
            patch(
                "src.memory.procedural_guidance.load_procedural_memory_guidance",
                AsyncMock(
                    side_effect=lambda intervention_type, **kwargs: ProceduralMemoryGuidance(
                        intervention_type=intervention_type
                    )
                ),
            )
        )
    return patches, mock_cm, mock_ws, mock_iq


def _axis_evidence_tuple(
    axis: str,
    *,
    source: str,
    bias: str,
    support_count: int,
    recency_score: float,
    confidence_score: float,
    quality_score: float,
    metadata_complete: bool = True,
) -> tuple[GuardianLearningAxisEvidence, ...]:
    evidence_by_axis = {
        axis: GuardianLearningAxisEvidence(
            axis=axis,
            field_name=learning_field_for_axis(axis),
            source=source,
            bias=bias,
            support_count=support_count,
            recency_score=recency_score,
            confidence_score=confidence_score,
            quality_score=quality_score,
            metadata_complete=metadata_complete,
        )
    }
    return tuple(
        evidence_by_axis.get(item_axis, neutral_axis_evidence(item_axis, source=source))
        for item_axis in ordered_learning_axes()
    )


@pytest.mark.asyncio
async def test_deliver_broadcasts():
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Test", intervention_type="advisory", urgency=3)
        decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.act
        assert decision.delivery_decision is not None
        assert decision.delivery_decision.value == "deliver"
        mock_ws.broadcast.assert_called_once_with(msg)
        mock_iq.enqueue.assert_not_called()
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_native_channel_adapter_can_deliver_without_websocket():
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        msg = WSResponse(type="proactive", content="Native path", intervention_type="alert", urgency=4)
        with patch("src.observer.delivery._active_channel_adapters", return_value={"native_notification"}):
            decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.act
        mock_ws.broadcast.assert_not_called()
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert notification.body == "Native path"
    finally:
        await native_notification_queue.clear()
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_live_delivery_falls_back_to_native_when_browser_runtime_is_unavailable():
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(
        attempted_connections=0,
        delivered_connections=0,
        failed_connections=0,
    ))
    mock_ws.active_count = 0
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        msg = WSResponse(type="proactive", content="Fallback to native", intervention_type="advisory", urgency=3)
        with patch("src.observer.delivery._active_channel_adapters", return_value={"websocket", "native_notification"}):
            decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.act
        mock_ws.broadcast.assert_not_called()
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert notification.body == "Fallback to native"
        assert notification.continuation_mode == "open_thread"
    finally:
        await native_notification_queue.clear()
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_channel_routing_can_prefer_native_notification_for_live_delivery(tmp_path):
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    original_workspace_dir = settings.workspace_dir
    settings.workspace_dir = str(workspace_dir)
    save_extension_state_payload(
        {
            "extensions": {},
            "channel_routing": {
                "bindings": {
                    "live_delivery": {
                        "primary_transport": "native_notification",
                        "fallback_transport": "websocket",
                    }
                }
            },
        }
    )
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        msg = WSResponse(type="proactive", content="Route to native", intervention_type="advisory", urgency=2)
        with patch("src.observer.delivery._active_channel_adapters", return_value={"websocket", "native_notification"}):
            decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.act
        mock_ws.broadcast.assert_not_called()
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert notification.body == "Route to native"
    finally:
        await native_notification_queue.clear()
        settings.workspace_dir = original_workspace_dir
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_native_channel_adapter_can_deliver_queued_bundle_without_websocket():
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    mock_iq.peek_all = AsyncMock(
        return_value=[
            MagicMock(id="queued-1", content="Queued update", intervention_id="intervention-1"),
        ]
    )
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        with patch("src.observer.delivery._active_channel_adapters", return_value={"native_notification"}):
            delivered = await deliver_queued_bundle()

        assert delivered == 1
        mock_ws.broadcast.assert_not_called()
        # Native bundle cleanup is performed by the outbox transaction so a
        # crash between enqueue and deletion cannot duplicate or lose source
        # insights.
        mock_iq.delete_many.assert_not_called()
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert "Queued update" in notification.body
    finally:
        await native_notification_queue.clear()
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_native_bundle_delivery_preserves_shared_thread_continuity(async_db):
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    mock_iq.peek_all = AsyncMock(
        return_value=[
            MagicMock(
                id="queued-1",
                content="Queued update one",
                intervention_id="intervention-1",
                session_id="session-123",
            ),
            MagicMock(
                id="queued-2",
                content="Queued update two",
                intervention_id="intervention-2",
                session_id="session-123",
            ),
        ]
    )
    for p in patches:
        p.start()
    try:
        async with async_db() as db:
            db.add(Session(id="session-123", owner_principal_id="operator:test-delivery"))
        await native_notification_queue.clear()
        with patch("src.observer.delivery._active_channel_adapters", return_value={"native_notification"}):
            delivered = await deliver_queued_bundle()

        assert delivered == 2
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert notification.session_id == "session-123"
        assert notification.thread_id == "session-123"
        assert notification.thread_source == "session"
        assert notification.continuation_mode == "resume_thread"
        assert "Queued update one" in (notification.resume_message or "")
    finally:
        await native_notification_queue.clear()
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_native_bundle_delivery_partitions_mixed_sessions_into_separate_notifications(async_db):
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    mock_iq.peek_all = AsyncMock(
        return_value=[
            MagicMock(
                id="queued-1",
                content="Queued update one",
                intervention_id="intervention-1",
                session_id="session-123",
            ),
            MagicMock(
                id="queued-2",
                content="Queued update two",
                intervention_id="intervention-2",
                session_id="session-456",
            ),
        ]
    )
    for p in patches:
        p.start()
    try:
        async with async_db() as db:
            db.add(Session(id="session-123", owner_principal_id="operator:test-delivery"))
            db.add(Session(id="session-456", owner_principal_id="operator:test-delivery"))
        await native_notification_queue.clear()
        with patch("src.observer.delivery._active_channel_adapters", return_value={"native_notification"}):
            delivered = await deliver_queued_bundle()

        assert delivered == 2
        notifications = await native_notification_queue.list()
        assert len(notifications) == 2
        assert {notification.thread_id for notification in notifications} == {"session-123", "session-456"}
        assert {notification.continuation_mode for notification in notifications} == {"resume_thread"}
        assert mock_iq.delete_many.await_count == 0
    finally:
        await native_notification_queue.clear()
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_channel_routing_can_prefer_native_notification_for_bundle_delivery(tmp_path):
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    original_workspace_dir = settings.workspace_dir
    settings.workspace_dir = str(workspace_dir)
    save_extension_state_payload(
        {
            "extensions": {},
            "channel_routing": {
                "bindings": {
                    "bundle_delivery": {
                        "primary_transport": "native_notification",
                        "fallback_transport": "websocket",
                    }
                }
            },
        }
    )
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    mock_iq.peek_all = AsyncMock(
        return_value=[
            MagicMock(id="queued-1", content="Queued update", intervention_id="intervention-1"),
        ]
    )
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        with patch("src.observer.delivery._active_channel_adapters", return_value={"websocket", "native_notification"}):
            delivered = await deliver_queued_bundle()

        assert delivered == 1
        mock_ws.broadcast.assert_not_called()
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert "Queued update" in notification.body
    finally:
        await native_notification_queue.clear()
        settings.workspace_dir = original_workspace_dir
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_channel_routing_can_prefer_websocket_for_scheduled_delivery(tmp_path):
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    original_workspace_dir = settings.workspace_dir
    settings.workspace_dir = str(workspace_dir)
    save_extension_state_payload(
        {
            "extensions": {},
            "channel_routing": {
                "bindings": {
                    "scheduled_delivery": {
                        "primary_transport": "websocket",
                        "fallback_transport": "native_notification",
                    }
                }
            },
        }
    )
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        msg = WSResponse(type="proactive", content="Scheduled route", intervention_type="advisory", urgency=2)
        with patch("src.observer.delivery._active_channel_adapters", return_value={"websocket", "native_notification"}):
            decision = await deliver_or_queue(msg, is_scheduled=True)

        assert decision.action == InterventionAction.act
        mock_ws.broadcast.assert_called_once_with(msg)
        assert await native_notification_queue.count() == 0
    finally:
        await native_notification_queue.clear()
        settings.workspace_dir = original_workspace_dir
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_channel_routing_can_prefer_native_notification_for_alert_delivery(tmp_path):
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    original_workspace_dir = settings.workspace_dir
    settings.workspace_dir = str(workspace_dir)
    save_extension_state_payload(
        {
            "extensions": {},
            "channel_routing": {
                "bindings": {
                    "alert_delivery": {
                        "primary_transport": "native_notification",
                        "fallback_transport": "websocket",
                    }
                }
            },
        }
    )
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        msg = WSResponse(type="proactive", content="Alert route", intervention_type="alert", urgency=5)
        with patch("src.observer.delivery._active_channel_adapters", return_value={"websocket", "native_notification"}):
            decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.act
        mock_ws.broadcast.assert_not_called()
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert notification.body == "Alert route"
    finally:
        await native_notification_queue.clear()
        settings.workspace_dir = original_workspace_dir
        for p in patches:
            p.stop()


def test_active_channel_adapters_fall_back_to_builtin_transports_when_none_are_active(tmp_path):
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    original_workspace_dir = settings.workspace_dir
    settings.workspace_dir = str(workspace_dir)
    try:
        save_extension_state_payload(
            {
                "extensions": {
                    "seraph.core-channel-adapters": {
                        "connector_state": {
                            "channels/websocket.yaml": {"enabled": False},
                            "channels/native-notification.yaml": {"enabled": False},
                        }
                    }
                }
            }
        )
        assert _active_channel_adapters() == {"websocket", "native_notification"}
    finally:
        settings.workspace_dir = original_workspace_dir


def test_active_channel_adapters_keep_builtin_transport_for_unclaimed_route(tmp_path):
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    original_workspace_dir = settings.workspace_dir
    settings.workspace_dir = str(workspace_dir)
    try:
        save_extension_state_payload({"extensions": {}})
        with (
            patch(
                "src.extensions.channels.select_active_channel_adapters",
                return_value=[
                    type("Adapter", (), {"transport": "native_notification"})(),
                ],
            ),
            patch(
                "src.extensions.registry.ExtensionRegistry",
                return_value=type(
                    "Registry",
                    (),
                    {
                        "snapshot": lambda self: type(
                            "Snapshot",
                            (),
                            {"list_contributions": lambda _self, _kind: [object()]},
                        )()
                    },
                )(),
            ),
        ):
            assert _active_channel_adapters() == {"websocket", "native_notification"}
    finally:
        settings.workspace_dir = original_workspace_dir


@pytest.mark.asyncio
async def test_deliver_logs_runtime_audit(async_db):
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Test", intervention_type="advisory", urgency=3)
        await deliver_or_queue(msg)
        intervention = await guardian_feedback_repository.get(msg.intervention_id)

        events = await audit_repository.list_events(limit=10)
        assert intervention is not None
        assert intervention.latest_outcome == "delivered"
        assert intervention.transport == "websocket"
        assert any(
            event["event_type"] == "observer_delivery_delivered"
            and event["tool_name"] == "observer_delivery_gate"
            and event["details"]["intervention_type"] == "advisory"
            and event["details"]["user_state"] == "available"
            and event["details"]["policy_action"] == "act"
            and event["details"]["policy_reason"] == "available_capacity"
            and event["details"]["delivered_connections"] == 1
            and event["details"]["intervention_id"] == msg.intervention_id
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_deliver_decrements_budget():
    ctx = _make_context(attention_budget_remaining=3)
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Test", intervention_type="advisory", urgency=3)
        await deliver_or_queue(msg)

        mock_cm.decrement_attention_budget.assert_called_once()
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_deliver_ambient_no_budget_decrement():
    ctx = _make_context(attention_budget_remaining=3)
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="ambient", content="", intervention_type="ambient", state="on_track")
        decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.act
        mock_cm.decrement_attention_budget.assert_not_called()
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_queue_when_blocked():
    ctx = _make_context(user_state="deep_work")
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Queued msg", intervention_type="advisory", urgency=3)
        decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.bundle
        assert decision.delivery_decision is not None
        assert decision.delivery_decision.value == "queue"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_called_once_with(
            content="Queued msg",
            intervention_type="advisory",
            urgency=3,
            reasoning="",
            intervention_id=msg.intervention_id,
            session_id=None,
            owner_principal_id="service:test-delivery",
            operator_session_id=None,
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_deliver_uses_procedural_memory_guidance_when_heuristic_signal_is_neutral(async_db):
    await sync_learning_signal_memories(
        intervention_type="advisory",
        signal=GuardianLearningSignal(
            intervention_type="advisory",
            helpful_count=1,
            not_helpful_count=0,
            acknowledged_count=2,
            failed_count=0,
            bias="neutral",
            phrasing_bias="neutral",
            cadence_bias="neutral",
            channel_bias="prefer_native_notification",
            escalation_bias="neutral",
            timing_bias="neutral",
            blocked_state_bias="prefer_async_for_blocked_state",
            suppression_bias="neutral",
            thread_preference_bias="neutral",
            blocked_direct_failure_count=0,
            blocked_native_success_count=2,
            available_direct_success_count=0,
        ),
    )

    ctx = _make_context(user_state="deep_work")
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        msg = WSResponse(
            type="proactive",
            content="Keep this as an async reminder.",
            intervention_type="advisory",
            urgency=3,
        )
        with patch(
            "src.guardian.feedback.guardian_feedback_repository.get_learning_signal",
            AsyncMock(return_value=GuardianLearningSignal.neutral("advisory")),
        ), patch(
            "src.observer.delivery._active_channel_adapters",
            return_value={"native_notification"},
        ):
            decision = await deliver_or_queue(msg)

        intervention = await guardian_feedback_repository.get(msg.intervention_id)

        assert decision.action == InterventionAction.act
        assert decision.reason == "learned_blocked_state_async"
        assert mock_ws.broadcast.call_count == 0
        assert intervention is not None
        assert intervention.policy_reason == "learned_blocked_state_async"
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert notification.body == "Keep this as an async reminder."

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["details"]["learning_signal_source"] == "heuristic_plus_procedural_memory"
            and event["details"]["learning_channel_bias"] == "prefer_native_notification"
            and event["details"]["learning_blocked_state_bias"] == "prefer_async_for_blocked_state"
            and event["details"]["policy_reason"] == "learned_blocked_state_async"
            and event["details"]["procedural_learning_lesson_types"] == ["channel", "blocked_state"]
            and event["details"]["attempted_connections"] == 1
            and event["details"]["delivered_connections"] == 0
            and event["details"]["queued_connections"] == 1
            and event["details"]["failed_connections"] == 0
            for event in events
        )
    finally:
        await native_notification_queue.clear()
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_deliver_prefers_native_transport_when_procedural_memory_promotes_async_delivery(async_db):
    await sync_learning_signal_memories(
        intervention_type="advisory",
        signal=GuardianLearningSignal(
            intervention_type="advisory",
            helpful_count=1,
            not_helpful_count=0,
            acknowledged_count=2,
            failed_count=0,
            bias="neutral",
            phrasing_bias="neutral",
            cadence_bias="neutral",
            channel_bias="prefer_native_notification",
            escalation_bias="prefer_async_native",
            timing_bias="neutral",
            blocked_state_bias="prefer_async_for_blocked_state",
            suppression_bias="neutral",
            thread_preference_bias="neutral",
            blocked_direct_failure_count=0,
            blocked_native_success_count=2,
            available_direct_success_count=0,
        ),
    )

    ctx = _make_context(user_state="deep_work")
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    mock_cm.is_daemon_connected.return_value = True
    mock_ws.broadcast = AsyncMock(
        return_value=BroadcastResult(
            attempted_connections=1,
            delivered_connections=1,
            failed_connections=0,
        )
    )
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        msg = WSResponse(
            type="proactive",
            content="Keep this native even when the browser is connected.",
            intervention_type="advisory",
            urgency=3,
        )
        with patch(
            "src.guardian.feedback.guardian_feedback_repository.get_learning_signal",
            AsyncMock(return_value=GuardianLearningSignal.neutral("advisory")),
        ), patch(
            "src.observer.delivery._active_channel_adapters",
            return_value={"websocket", "native_notification"},
        ):
            decision = await deliver_or_queue(msg)

        intervention = await guardian_feedback_repository.get(msg.intervention_id)

        assert decision.action == InterventionAction.act
        assert decision.reason == "learned_async_native_delivery"
        mock_ws.broadcast.assert_not_called()
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert notification.body == "Keep this native even when the browser is connected."
        assert intervention is not None
        assert intervention.transport == "native_notification"

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["details"]["transport"] == "native_notification"
            and event["details"]["learning_signal_source"] == "heuristic_plus_procedural_memory"
            and event["details"]["transport_order"] == ["native_notification", "websocket"]
            and event["details"]["transport_order_adjustment"] == "learned_native_channel_preference"
            and event["details"]["attempted_connections"] == 1
            and event["details"]["delivered_connections"] == 0
            and event["details"]["queued_connections"] == 1
            and event["details"]["failed_connections"] == 0
            for event in events
        )
    finally:
        await native_notification_queue.clear()
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_deliver_uses_live_signal_when_conflicting_procedural_memory_is_stale(async_db):
    live_signal = GuardianLearningSignal(
        intervention_type="advisory",
        helpful_count=0,
        not_helpful_count=3,
        acknowledged_count=0,
        failed_count=1,
        bias="reduce_interruptions",
        phrasing_bias="neutral",
        cadence_bias="neutral",
        channel_bias="neutral",
        escalation_bias="neutral",
        timing_bias="neutral",
        blocked_state_bias="neutral",
        suppression_bias="extend_suppression",
        thread_preference_bias="neutral",
        blocked_direct_failure_count=0,
        blocked_native_success_count=0,
        available_direct_success_count=0,
        axis_evidence=_axis_evidence_tuple(
            "delivery",
            source="live_signal",
            bias="reduce_interruptions",
            support_count=4,
            recency_score=0.95,
            confidence_score=1.0,
            quality_score=1.0,
        ),
    )
    procedural_guidance = ProceduralMemoryGuidance(
        intervention_type="advisory",
        bias="prefer_direct_delivery",
        lesson_types=("delivery",),
        axis_evidence=_axis_evidence_tuple(
            "delivery",
            source="procedural_memory",
            bias="prefer_direct_delivery",
            support_count=1,
            recency_score=0.0,
            confidence_score=0.63,
            quality_score=0.4,
        ),
    )

    ctx = _make_context(user_state="available")
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, use_actual_learning_signal=True)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(
            type="proactive",
            content="This should still queue because the live signal is stronger.",
            intervention_type="advisory",
            urgency=2,
        )
        with patch(
            "src.guardian.feedback.guardian_feedback_repository.get_learning_signal",
            AsyncMock(return_value=live_signal),
        ), patch(
            "src.memory.procedural_guidance.load_procedural_memory_guidance",
            AsyncMock(return_value=procedural_guidance),
        ):
            decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.bundle
        assert decision.reason == "recent_negative_feedback"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_called_once()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["details"]["learning_signal_source"] == "heuristic_only"
            and event["details"]["learning_bias"] == "reduce_interruptions"
            and event["details"]["learning_arbitration_mode"] == "evidence_weighted"
            and event["details"]["learning_arbitration_sources"]["delivery"] == "live_signal"
            and event["details"]["learning_arbitration_reasons"]["delivery"] == "live_signal_stronger"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_deliver_prefers_scoped_project_and_thread_guidance_over_global_memory(async_db):
    global_scope = {
        "writer": "guardian_feedback",
        "memory_scope": "procedural_learning",
        "intervention_type": "advisory",
        "lesson_type": "delivery",
    }
    scoped_scope = {
        **global_scope,
        "continuity_thread_id": "atlas-thread",
        "active_project": "Atlas",
    }

    await memory_repository.sync_scoped_memory(
        kind=MemoryKind.procedural,
        scope=global_scope,
        content="Global: direct delivery is usually tolerated when the user is available.",
        summary="Global: direct delivery is usually tolerated when the user is available.",
        confidence=0.9,
        reinforcement=1.6,
        metadata={"bias_value": "prefer_direct_delivery", "support_count": 2},
    )
    await memory_repository.sync_scoped_memory(
        kind=MemoryKind.procedural,
        scope=scoped_scope,
        content="Scoped: reduce direct interruptions on Atlas work.",
        summary="Scoped: reduce direct interruptions on Atlas work.",
        confidence=0.92,
        reinforcement=1.8,
        metadata={"bias_value": "reduce_interruptions", "support_count": 2},
    )

    ctx = _make_context(user_state="available", active_project="Atlas")
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, persist_intervention=False)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(
            type="proactive",
            content="Respect the scoped project guidance.",
            intervention_type="advisory",
            urgency=2,
        )
        decision = await deliver_or_queue(msg, session_id="atlas-thread")

        assert decision.action == InterventionAction.bundle
        assert decision.reason == "recent_negative_feedback"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_called_once()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["details"]["learning_bias"] == "reduce_interruptions"
            and event["details"]["learning_arbitration_sources"]["delivery"] == "procedural_memory"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_deliver_prefers_thread_scoped_procedural_guidance_over_project_or_global_scope(async_db):
    await sync_learning_signal_memories(
        intervention_type="advisory",
        signal=GuardianLearningSignal(
            intervention_type="advisory",
            helpful_count=2,
            not_helpful_count=0,
            acknowledged_count=0,
            failed_count=0,
            bias="prefer_direct_delivery",
            phrasing_bias="neutral",
            cadence_bias="neutral",
            channel_bias="neutral",
            escalation_bias="neutral",
            timing_bias="neutral",
            blocked_state_bias="neutral",
            suppression_bias="neutral",
            thread_preference_bias="neutral",
            blocked_direct_failure_count=0,
            blocked_native_success_count=0,
            available_direct_success_count=2,
        ),
    )
    await sync_learning_signal_memories(
        intervention_type="advisory",
        signal=GuardianLearningSignal(
            intervention_type="advisory",
            helpful_count=0,
            not_helpful_count=2,
            acknowledged_count=0,
            failed_count=1,
            bias="reduce_interruptions",
            phrasing_bias="neutral",
            cadence_bias="neutral",
            channel_bias="neutral",
            escalation_bias="neutral",
            timing_bias="neutral",
            blocked_state_bias="neutral",
            suppression_bias="extend_suppression",
            thread_preference_bias="neutral",
            blocked_direct_failure_count=0,
            blocked_native_success_count=0,
            available_direct_success_count=0,
        ),
        continuity_thread_id="session-1",
        active_project="Atlas",
    )

    ctx = _make_context(
        user_state="available",
        active_project="Atlas",
        interruption_cost="high",
        salience_level="high",
        salience_reason="current_event",
        observer_confidence="grounded",
    )
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(
            type="proactive",
            content="Scoped guidance should keep this queued.",
            intervention_type="advisory",
            urgency=2,
        )
        with patch(
            "src.guardian.feedback.guardian_feedback_repository.get_learning_signal",
            AsyncMock(return_value=GuardianLearningSignal.neutral("advisory")),
        ):
            decision = await deliver_or_queue(
                msg,
                guardian_confidence="grounded",
                session_id="session-1",
            )

        assert decision.action == InterventionAction.bundle
        assert decision.reason == "recent_negative_feedback"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_called_once()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["details"]["learning_bias"] == "reduce_interruptions"
            and event["details"]["learning_signal_source"] == "heuristic_plus_procedural_memory"
            and event["details"]["procedural_learning_lesson_types"] == ["delivery", "suppression"]
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_deliver_prefers_context_scoped_guidance_over_conflicting_global_memory(async_db):
    await sync_learning_signal_memories(
        intervention_type="advisory",
        signal=GuardianLearningSignal(
            intervention_type="advisory",
            helpful_count=0,
            not_helpful_count=2,
            acknowledged_count=0,
            failed_count=0,
            bias="reduce_interruptions",
            phrasing_bias="neutral",
            cadence_bias="bundle_more",
            channel_bias="neutral",
            escalation_bias="neutral",
            timing_bias="neutral",
            blocked_state_bias="neutral",
            suppression_bias="neutral",
            thread_preference_bias="neutral",
            blocked_direct_failure_count=0,
            blocked_native_success_count=0,
            available_direct_success_count=0,
        ),
    )
    await sync_learning_signal_memories(
        intervention_type="advisory",
        signal=GuardianLearningSignal(
            intervention_type="advisory",
            helpful_count=2,
            not_helpful_count=0,
            acknowledged_count=0,
            failed_count=0,
            bias="prefer_direct_delivery",
            phrasing_bias="be_more_direct",
            cadence_bias="neutral",
            channel_bias="neutral",
            escalation_bias="neutral",
            timing_bias="prefer_available_windows",
            blocked_state_bias="neutral",
            suppression_bias="resume_faster",
            thread_preference_bias="prefer_existing_thread",
            blocked_direct_failure_count=0,
            blocked_native_success_count=0,
            available_direct_success_count=2,
        ),
        continuity_thread_id="atlas-thread",
        active_project="Atlas",
    )

    ctx = _make_context(user_state="available", active_project="Atlas")
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(
            type="proactive",
            content="This should use the scoped Atlas guidance.",
            intervention_type="advisory",
            urgency=2,
        )
        with patch(
            "src.guardian.feedback.guardian_feedback_repository.get_learning_signal",
            AsyncMock(return_value=GuardianLearningSignal.neutral("advisory")),
        ):
            decision = await deliver_or_queue(msg, session_id="atlas-thread")

        assert decision.action == InterventionAction.act
        assert decision.reason != "recent_negative_feedback"
        mock_ws.broadcast.assert_called_once()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_delivered"
            and event["details"]["learning_bias"] == "prefer_direct_delivery"
            and event["details"]["learning_timing_bias"] == "prefer_available_windows"
            and event["details"]["procedural_learning_lesson_types"] == ["delivery", "timing", "suppression"]
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_queue_logs_runtime_audit(async_db):
    ctx = _make_context(user_state="deep_work")
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Queued msg", intervention_type="advisory", urgency=3)
        await deliver_or_queue(msg)
        intervention = await guardian_feedback_repository.get(msg.intervention_id)

        events = await audit_repository.list_events(limit=10)
        assert intervention is not None
        assert intervention.latest_outcome == "queued"
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["tool_name"] == "observer_delivery_gate"
            and event["details"]["user_state"] == "deep_work"
            and event["details"]["interruption_mode"] == "balanced"
            and event["details"]["policy_action"] == "bundle"
            and event["details"]["policy_reason"] == "blocked_state"
            and event["details"]["intervention_id"] == msg.intervention_id
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_queue_when_no_budget():
    ctx = _make_context(attention_budget_remaining=0)
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Budget depleted", intervention_type="advisory", urgency=3)
        decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.bundle
        assert decision.reason == "attention_budget_exhausted"
        mock_ws.broadcast.assert_not_called()
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_queue_when_recent_negative_feedback(async_db):
    first = await guardian_feedback_repository.create_intervention(
        session_id=None,
        message_type="proactive",
        intervention_type="advisory",
        urgency=2,
        content="Stretch reminder.",
        reasoning="available_capacity",
        is_scheduled=False,
        guardian_confidence="grounded",
        data_quality="good",
        user_state="available",
        interruption_mode="balanced",
        policy_action="act",
        policy_reason="available_capacity",
        delivery_decision="deliver",
        latest_outcome="delivered",
        transport="websocket",
    )
    await guardian_feedback_repository.record_feedback(first.id, feedback_type="not_helpful")
    second = await guardian_feedback_repository.create_intervention(
        session_id=None,
        message_type="proactive",
        intervention_type="advisory",
        urgency=2,
        content="Another stretch reminder.",
        reasoning="available_capacity",
        is_scheduled=False,
        guardian_confidence="grounded",
        data_quality="good",
        user_state="available",
        interruption_mode="balanced",
        policy_action="act",
        policy_reason="available_capacity",
        delivery_decision="deliver",
        latest_outcome="delivered",
        transport="websocket",
    )
    await guardian_feedback_repository.record_feedback(second.id, feedback_type="not_helpful")

    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, use_actual_learning_signal=True)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Try this again", intervention_type="advisory", urgency=3)
        decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.bundle
        assert decision.reason == "recent_negative_feedback"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_called_once()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["details"]["learning_bias"] == "reduce_interruptions"
            and event["details"]["learning_not_helpful_count"] == 2
            and event["details"]["policy_reason"] == "recent_negative_feedback"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_learned_direct_delivery_overrides_high_interrupt_bundle(async_db):
    for content in ("That nudge helped.", "That timing was right again."):
        intervention = await guardian_feedback_repository.create_intervention(
            session_id=None,
            message_type="proactive",
            intervention_type="advisory",
            urgency=2,
            content=content,
            reasoning="available_capacity",
            is_scheduled=False,
            guardian_confidence="grounded",
            data_quality="good",
            user_state="available",
            interruption_mode="balanced",
            policy_action="act",
            policy_reason="available_capacity",
            delivery_decision="deliver",
            latest_outcome="delivered",
            transport="websocket",
        )
        await guardian_feedback_repository.record_feedback(intervention.id, feedback_type="helpful")

    ctx = _make_context(
        observer_confidence="grounded",
        salience_level="high",
        salience_reason="aligned_work_activity",
        interruption_cost="high",
    )
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, use_actual_learning_signal=True)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Ship this while the context is fresh.", intervention_type="advisory", urgency=2)
        decision = await deliver_or_queue(msg, guardian_confidence="grounded")

        assert decision.action == InterventionAction.act
        assert decision.reason == "learned_direct_delivery"
        mock_ws.broadcast.assert_called_once_with(msg)
        mock_iq.enqueue.assert_not_called()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_delivered"
            and event["details"]["learning_bias"] == "prefer_direct_delivery"
            and event["details"]["policy_reason"] == "learned_direct_delivery"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_project_scoped_negative_learning_overrides_global_direct_delivery(async_db):
    for content in ("Global success one.", "Global success two."):
        intervention = await guardian_feedback_repository.create_intervention(
            session_id=None,
            message_type="proactive",
            intervention_type="advisory",
            urgency=2,
            content=content,
            reasoning="available_capacity",
            is_scheduled=False,
            guardian_confidence="grounded",
            data_quality="good",
            user_state="available",
            interruption_mode="balanced",
            policy_action="act",
            policy_reason="available_capacity",
            delivery_decision="deliver",
            latest_outcome="delivered",
        )
        await guardian_feedback_repository.update_outcome(
            intervention.id,
            latest_outcome="delivered",
            transport="websocket",
        )
        await guardian_feedback_repository.record_feedback(intervention.id, feedback_type="helpful")

    for content in ("Atlas interruption failed once.", "Atlas interruption failed twice."):
        intervention = await guardian_feedback_repository.create_intervention(
            session_id=None,
            message_type="proactive",
            intervention_type="advisory",
            urgency=2,
            content=content,
            reasoning="available_capacity",
            is_scheduled=False,
            guardian_confidence="grounded",
            data_quality="good",
            user_state="available",
            interruption_mode="balanced",
            policy_action="act",
            policy_reason="available_capacity",
            delivery_decision="deliver",
            latest_outcome="delivered",
            active_project="Atlas",
        )
        await guardian_feedback_repository.update_outcome(
            intervention.id,
            latest_outcome="delivered",
            transport="websocket",
        )
        await guardian_feedback_repository.record_feedback(intervention.id, feedback_type="not_helpful")

    ctx = _make_context(
        observer_confidence="grounded",
        salience_level="high",
        salience_reason="aligned_work_activity",
        interruption_cost="high",
        active_project="Atlas",
    )
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, use_actual_learning_signal=True)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(
            type="proactive",
            content="Interrupt Atlas work now.",
            intervention_type="advisory",
            urgency=2,
        )
        decision = await deliver_or_queue(msg, guardian_confidence="grounded")

        assert decision.action == InterventionAction.bundle
        assert decision.reason == "recent_negative_feedback"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_called_once()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["details"]["learning_bias"] == "reduce_interruptions"
            and event["details"]["live_learning_scope"] == "project"
            and event["details"]["learning_not_helpful_count"] == 2
            and event["details"]["policy_reason"] == "recent_negative_feedback"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_acknowledged_native_feedback_can_lower_notification_threshold(async_db):
    for content in ("Acked from desktop once.", "Acked from desktop twice."):
        intervention = await guardian_feedback_repository.create_intervention(
            session_id=None,
            message_type="proactive",
            intervention_type="advisory",
            urgency=2,
            content=content,
            reasoning="available_capacity",
            is_scheduled=False,
            guardian_confidence="grounded",
            data_quality="good",
            user_state="available",
            interruption_mode="balanced",
            policy_action="act",
            policy_reason="available_capacity",
            delivery_decision="deliver",
            latest_outcome="delivered",
            transport="native_notification",
        )
        await guardian_feedback_repository.record_feedback(intervention.id, feedback_type="acknowledged")

    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx, use_actual_learning_signal=True)
    mock_cm.is_daemon_connected.return_value = True
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(0, 0, 0))
    for p in patches:
        p.start()
    try:
        await native_notification_queue.clear()
        msg = WSResponse(type="proactive", content="Medium urgency desktop hint.", intervention_type="advisory", urgency=2)
        decision = await deliver_or_queue(msg, guardian_confidence="grounded")

        assert decision.action == InterventionAction.act
        notification = await native_notification_queue.peek()
        assert notification is not None
        assert notification.body == "Medium urgency desktop hint."

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["details"]["transport"] == "native_notification"
            and event["details"]["learning_channel_bias"] == "prefer_native_notification"
            and event["details"]["delivered_connections"] == 0
            and event["details"]["queued_connections"] == 1
            for event in events
        )
    finally:
        await native_notification_queue.clear()
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_high_salience_calibration_delivers_despite_high_interruption_cost(async_db):
    ctx = _make_context(
        attention_budget_remaining=1,
        observer_confidence="grounded",
        salience_level="high",
        salience_reason="aligned_work_activity",
        interruption_cost="high",
    )
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="This work is directly on your active goal.", intervention_type="advisory", urgency=3)
        decision = await deliver_or_queue(msg, guardian_confidence="grounded")

        assert decision.action == InterventionAction.act
        assert decision.reason == "calibrated_high_salience"
        mock_ws.broadcast.assert_called_once_with(msg)
        mock_iq.enqueue.assert_not_called()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_delivered"
            and event["details"]["policy_action"] == "act"
            and event["details"]["policy_reason"] == "calibrated_high_salience"
            and event["details"]["salience_reason"] == "aligned_work_activity"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_degraded_observer_confidence_defers_without_transport_or_queue(async_db):
    ctx = _make_context(
        observer_confidence="degraded",
        salience_level="high",
        salience_reason="aligned_work_activity",
        interruption_cost="high",
    )
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Hold off until confidence is better.", intervention_type="advisory", urgency=3)
        decision = await deliver_or_queue(msg, guardian_confidence="grounded")

        assert decision.action == InterventionAction.defer
        assert decision.reason == "low_observer_confidence"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_not_called()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_deferred"
            and event["details"]["policy_reason"] == "low_observer_confidence"
            and event["details"]["salience_reason"] == "aligned_work_activity"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_urgent_delivers_through_blocked():
    ctx = _make_context(user_state="deep_work", interruption_mode="focus", attention_budget_remaining=0)
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Urgent!", intervention_type="alert", urgency=5)
        decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.act
        assert decision.reason == "urgent"
        mock_ws.broadcast.assert_called_once()
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_delivery_failure_logs_runtime_audit(async_db):
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    mock_ws.broadcast.side_effect = RuntimeError("socket down")
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Test", intervention_type="advisory", urgency=3)
        with pytest.raises(RuntimeError, match="socket down"):
            await deliver_or_queue(msg)

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_failed"
            and event["tool_name"] == "observer_delivery_gate"
            and event["details"]["delivery_decision"] == "deliver"
            and event["details"]["error"] == "socket down"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_delivery_transport_failure_logs_runtime_audit(async_db):
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(
        attempted_connections=1,
        delivered_connections=0,
        failed_connections=1,
    ))
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Test", intervention_type="advisory", urgency=3)
        decision = await deliver_or_queue(msg)
        intervention = await guardian_feedback_repository.get(msg.intervention_id)

        assert decision.action == InterventionAction.act
        mock_cm.decrement_attention_budget.assert_not_called()
        assert intervention is not None
        assert intervention.latest_outcome == "failed"

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_failed"
            and event["tool_name"] == "observer_delivery_gate"
            and event["details"]["delivery_decision"] == "deliver"
            and event["details"]["error"] == "all_connections_failed"
            and event["details"]["attempted_connections"] == 1
            and event["details"]["delivered_connections"] == 0
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_delivery_reroutes_to_native_notification_when_daemon_connected(async_db):
    await native_notification_queue.clear()
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    mock_cm.is_daemon_connected.return_value = True
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(
        attempted_connections=0,
        delivered_connections=0,
        failed_connections=0,
    ))
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Native fallback", intervention_type="advisory", urgency=3)
        decision = await deliver_or_queue(msg)
        intervention = await guardian_feedback_repository.get(msg.intervention_id)

        assert decision.action == InterventionAction.act
        assert await native_notification_queue.count() == 1
        mock_iq.enqueue.assert_not_called()
        mock_cm.decrement_attention_budget.assert_not_called()
        assert intervention is not None
        assert intervention.transport == "native_notification"
        assert intervention.latest_outcome == "queued"
        assert intervention.notification_id is not None

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_queued"
            and event["tool_name"] == "observer_delivery_gate"
            and event["details"]["transport"] == "native_notification"
            and event["details"]["notification_id"] is not None
            and event["details"]["intervention_id"] == msg.intervention_id
            and event["details"]["attempted_connections"] == 1
            and event["details"]["delivered_connections"] == 0
            and event["details"]["queued_connections"] == 1
            and event["details"]["failed_connections"] == 0
            for event in events
        )
    finally:
        await native_notification_queue.clear()
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_delivery_audit_fails_open():
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Test", intervention_type="advisory", urgency=3)
        with patch("src.audit.runtime.audit_repository.log_event", new_callable=AsyncMock, side_effect=RuntimeError("audit down")):
            decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.act
        mock_ws.broadcast.assert_called_once_with(msg)
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_defer_when_winding_down(async_db):
    ctx = _make_context(user_state="winding_down")
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="Wrap up the inbox.", intervention_type="advisory", urgency=3)
        decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.defer
        assert decision.reason == "winding_down_quiet_hours"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_not_called()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_deferred"
            and event["tool_name"] == "observer_delivery_gate"
            and event["details"]["policy_action"] == "defer"
            and event["details"]["policy_reason"] == "winding_down_quiet_hours"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_stay_silent_for_empty_proactive_message(async_db):
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(type="proactive", content="", intervention_type="advisory", urgency=2)
        decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.stay_silent
        assert decision.reason == "empty_content"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_not_called()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_silenced"
            and event["tool_name"] == "observer_delivery_gate"
            and event["details"]["policy_action"] == "stay_silent"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_request_approval_policy_action_is_logged(async_db):
    ctx = _make_context()
    patches, mock_cm, mock_ws, mock_iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        msg = WSResponse(
            type="proactive",
            content="Open a high-risk action suggestion.",
            intervention_type="alert",
            urgency=4,
            reasoning="Needs confirmation",
            requires_approval=True,
        )
        decision = await deliver_or_queue(msg)

        assert decision.action == InterventionAction.request_approval
        assert decision.reason == "requires_approval"
        mock_ws.broadcast.assert_not_called()
        mock_iq.enqueue.assert_not_called()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "observer_delivery_approval_requested"
            and event["tool_name"] == "observer_delivery_gate"
            and event["details"]["policy_action"] == "request_approval"
            for event in events
        )
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_deliver_queued_bundle_empty():
    mock_iq = MagicMock()
    mock_iq.peek_all = AsyncMock(return_value=[])
    mock_iq.delete_many = AsyncMock(return_value=0)
    mock_ws = MagicMock()
    mock_ws.active_count = 1
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(
        attempted_connections=1,
        delivered_connections=1,
        failed_connections=0,
    ))

    with (
        patch("src.observer.insight_queue.insight_queue", mock_iq),
        patch("src.scheduler.connection_manager.ws_manager", mock_ws),
    ):
        count = await deliver_queued_bundle()

        assert count == 0
        mock_ws.broadcast.assert_not_called()


@pytest.mark.asyncio
async def test_deliver_queued_bundle_formats_correctly():
    mock_item1 = MagicMock(id="one", content="Calendar alert: standup")
    mock_item2 = MagicMock(id="two", content="Goal reminder: exercise")

    mock_iq = MagicMock()
    mock_iq.peek_all = AsyncMock(return_value=[mock_item1, mock_item2])
    mock_iq.delete_many = AsyncMock(return_value=2)
    mock_ws = MagicMock()
    mock_ws.active_count = 1
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(
        attempted_connections=1,
        delivered_connections=1,
        failed_connections=0,
    ))

    with (
        patch("src.observer.insight_queue.insight_queue", mock_iq),
        patch("src.scheduler.connection_manager.ws_manager", mock_ws),
    ):
        count = await deliver_queued_bundle()

        assert count == 2
        mock_ws.broadcast.assert_called_once()
        mock_iq.delete_many.assert_called_once_with(["one", "two"])
        call_args = mock_ws.broadcast.call_args[0][0]
        assert call_args.type == "proactive"
        assert call_args.intervention_type == "proactive_bundle"
        assert "2 updates" in call_args.content
        assert "Calendar alert: standup" in call_args.content
        assert "Goal reminder: exercise" in call_args.content


@pytest.mark.asyncio
async def test_deliver_queued_bundle_single_item():
    mock_item = MagicMock(id="one", content="Single update")

    mock_iq = MagicMock()
    mock_iq.peek_all = AsyncMock(return_value=[mock_item])
    mock_iq.delete_many = AsyncMock(return_value=1)
    mock_ws = MagicMock()
    mock_ws.active_count = 1
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(
        attempted_connections=1,
        delivered_connections=1,
        failed_connections=0,
    ))

    with (
        patch("src.observer.insight_queue.insight_queue", mock_iq),
        patch("src.scheduler.connection_manager.ws_manager", mock_ws),
    ):
        count = await deliver_queued_bundle()

        assert count == 1
        mock_iq.delete_many.assert_called_once_with(["one"])
        call_args = mock_ws.broadcast.call_args[0][0]
        assert "1 update)" in call_args.content


@pytest.mark.asyncio
async def test_deliver_queued_bundle_logs_delivery_runtime_audit(async_db):
    mock_item = MagicMock(id="one", content="Bundle update")
    mock_item.intervention_id = None
    mock_iq = MagicMock()
    mock_iq.peek_all = AsyncMock(return_value=[mock_item])
    mock_iq.delete_many = AsyncMock(return_value=1)
    mock_ws = MagicMock()
    mock_ws.active_count = 2
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(
        attempted_connections=2,
        delivered_connections=2,
        failed_connections=0,
    ))

    with (
        patch("src.observer.insight_queue.insight_queue", mock_iq),
        patch("src.scheduler.connection_manager.ws_manager", mock_ws),
    ):
        count = await deliver_queued_bundle()

    assert count == 1
    events = await audit_repository.list_events(limit=10)
    assert any(
        event["event_type"] == "observer_delivery_delivered"
        and event["tool_name"] == "observer_delivery_gate"
        and event["details"]["intervention_type"] == "proactive_bundle"
        and event["details"]["bundle_item_count"] == 1
        and event["details"]["delivered_connections"] == 2
        for event in events
    )


@pytest.mark.asyncio
async def test_deliver_queued_bundle_logs_transport_failure(async_db):
    mock_item = MagicMock(id="one", content="Bundle update")
    mock_item.intervention_id = None
    mock_iq = MagicMock()
    mock_iq.peek_all = AsyncMock(return_value=[mock_item])
    mock_iq.delete_many = AsyncMock(return_value=0)
    mock_ws = MagicMock()
    mock_ws.active_count = 1
    mock_ws.broadcast = AsyncMock(return_value=BroadcastResult(
        attempted_connections=1,
        delivered_connections=0,
        failed_connections=1,
    ))

    with (
        patch("src.observer.insight_queue.insight_queue", mock_iq),
        patch("src.scheduler.connection_manager.ws_manager", mock_ws),
    ):
        count = await deliver_queued_bundle()

    assert count == 0
    mock_iq.delete_many.assert_not_called()
    events = await audit_repository.list_events(limit=10)
    assert any(
        event["event_type"] == "observer_delivery_failed"
        and event["tool_name"] == "observer_delivery_gate"
        and event["details"]["intervention_type"] == "proactive_bundle"
        and event["details"]["bundle_item_count"] == 1
        and event["details"]["error"] == "all_connections_failed"
        and event["details"]["queue_retained"] is True
        for event in events
    )


@pytest.mark.asyncio
async def test_deliver_queued_bundle_with_no_active_channel_adapters_retains_queue(async_db):
    mock_item = MagicMock(id="one", content="Bundle update")
    mock_item.intervention_id = None
    mock_iq = MagicMock()
    mock_iq.peek_all = AsyncMock(return_value=[mock_item])
    mock_iq.delete_many = AsyncMock(return_value=0)
    mock_ws = MagicMock()
    mock_ws.active_count = 0
    mock_ws.broadcast = AsyncMock()

    with (
        patch("src.observer.insight_queue.insight_queue", mock_iq),
        patch("src.scheduler.connection_manager.ws_manager", mock_ws),
        patch("src.observer.delivery._active_channel_adapters", return_value=set()),
    ):
        count = await deliver_queued_bundle()

    assert count == 0
    mock_ws.broadcast.assert_not_called()
    mock_iq.delete_many.assert_not_called()
    events = await audit_repository.list_events(limit=10)
    assert any(
        event["event_type"] == "observer_delivery_failed"
        and event["tool_name"] == "observer_delivery_gate"
        and event["details"]["intervention_type"] == "proactive_bundle"
        and event["details"]["bundle_item_count"] == 1
        and event["details"]["error"] == "inactive+inactive"
        and event["details"]["route_status"] == "unavailable"
        and event["details"]["queue_retained"] is True
        and event["details"]["active_channel_adapters"] == []
        for event in events
    )


CALENDAR_FAILED = {"upcoming_events": [], "current_event": None, "observer_source_status": "degraded",
                   "observer_source_reason": "calendar_fetch_failed"}
GOALS_DEGRADED = {"active_goals_summary": "", "observer_source_status": "degraded"}


async def _refreshed_context(monkeypatch, **results):
    """A context from the real refresh; each source returns its result or raises it."""
    from src.observer import manager as manager_module

    def runner(result):
        async def run(**_kwargs):
            if isinstance(result, Exception):
                raise result
            return result
        return run
    sources = {"time": {"time_of_day": "morning", "day_of_week": "Monday", "is_working_hours": True}, **results}
    monkeypatch.setattr(manager_module, "_active_observer_definitions", lambda: [(name, name) for name in sources])
    monkeypatch.setattr(manager_module, "_OBSERVER_SOURCE_RUNNERS", {
        name: runner(result) for name, result in sources.items()})
    manager = manager_module.ContextManager()
    await manager.refresh()
    return manager


async def _deliver_unscheduled(ctx):
    patches, _cm, mock_ws, _iq = _patch_deps(ctx)
    for p in patches:
        p.start()
    try:
        decision = await deliver_or_queue(WSResponse(
            type="proactive", content="Review the launch notes.", intervention_type="advisory", urgency=2))
        return decision, mock_ws
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("calendar", [CALENDAR_FAILED, RuntimeError("calendar")], ids=["degraded", "error"])
async def test_an_unreadable_calendar_alone_never_holds_a_message_back(async_db, monkeypatch, calendar):
    ctx = (await _refreshed_context(monkeypatch, calendar=calendar)).get_context()
    # Still visible as degraded ...
    assert ctx.data_quality == "degraded" and ctx.calendar_unavailable
    assert ctx.to_dict()["only_calendar_unavailable"] is True
    # ... but it lowers no confidence and mutes nothing.
    assert (ctx.decision_quality, ctx.observer_confidence) == ("good", "grounded")
    decision, mock_ws = await _deliver_unscheduled(ctx)
    assert decision.action == InterventionAction.act
    mock_ws.broadcast.assert_called_once()
    events = await audit_repository.list_events(limit=10)
    delivered = [event for event in events if event["event_type"] == "observer_delivery_delivered"]
    assert delivered and delivered[0]["details"]["data_quality"] == "degraded"


@pytest.mark.asyncio
@pytest.mark.parametrize("results", [
    {"calendar": CALENDAR_FAILED, "goals": GOALS_DEGRADED},
    {"calendar": CALENDAR_FAILED, "git": RuntimeError("git")},
    {"calendar": {"upcoming_events": [], "current_event": None}, "goals": GOALS_DEGRADED},
    {"calendar": {**CALENDAR_FAILED, "observer_inactive": True}},
], ids=["calendar_and_goals", "calendar_and_git_error", "goals_only", "observer_blocked_mid_refresh"])
async def test_any_other_degraded_source_still_defers(async_db, monkeypatch, results):
    ctx = (await _refreshed_context(monkeypatch, **results)).get_context()
    assert (ctx.data_quality, ctx.decision_quality, ctx.observer_confidence) == ("degraded", "degraded", "partial")
    decision, mock_ws = await _deliver_unscheduled(ctx)
    assert (decision.action, decision.reason) == (InterventionAction.defer, "degraded_observer_state")
    mock_ws.broadcast.assert_not_called()


@pytest.mark.asyncio
async def test_a_calendar_failure_never_hides_an_inactive_observer_or_an_unrefreshed_scope(async_db, monkeypatch):
    """Both are derived from a calendar-only snapshot and must not inherit its exemption."""
    from src.observer.manager import _observer_inactive

    manager = await _refreshed_context(monkeypatch, calendar=CALENDAR_FAILED)
    unscoped = manager.get_context()
    assert unscoped.only_calendar_unavailable
    inactive = _observer_inactive(unscoped, "observer_inactive:cordis_boot_proof_missing")
    fallback = manager.get_context(owner_principal_id="operator", owner_session_id="root")
    for ctx, quality, reason in ((inactive, "stale", "low_observer_confidence"),
                                 (fallback, "degraded", "degraded_observer_state")):
        assert (ctx.decision_quality, ctx.only_calendar_unavailable) == (quality, False)
        decision, mock_ws = await _deliver_unscheduled(ctx)
        assert (decision.action, decision.reason) == (InterventionAction.defer, reason)
        mock_ws.broadcast.assert_not_called()


async def _default_sources_manager(monkeypatch, *, calendar=None, **scope):
    """A real refresh of the default sources: the real goals source, and the real unconfigured calendar unless given."""
    from src.observer import manager as manager_module
    from src.observer.sources import calendar_source, time_source

    monkeypatch.setattr(time_source, "gather_time", lambda: {
        "time_of_day": "morning", "day_of_week": "Monday", "is_working_hours": True})
    if calendar is not None:
        monkeypatch.setattr(calendar_source, "gather_calendar", AsyncMock(return_value=calendar))
    assert {kind for kind, _ in manager_module._active_observer_definitions()} == {"time", "calendar", "git", "goals"}
    manager = manager_module.ContextManager()
    return manager, await manager.refresh(**scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("principal_id", [None, "service:scheduler:goal_check"], ids=["startup", "scheduler_job"])
@pytest.mark.parametrize("calendar,quality", [
    (None, "good"),
    ({"upcoming_events": [], "current_event": None}, "good"),
    (CALENDAR_FAILED, "degraded"),
], ids=["calendar_unconfigured", "calendar_working", "calendar_failed"])
async def test_goals_left_out_of_an_unscoped_refresh_never_hold_a_message_back(
    async_db, monkeypatch, principal_id, calendar, quality,
):
    """#1361: goals are private to a scope, so leaving them out is expected, not a fault."""
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.goals.repository import goal_repository

    list_goals = AsyncMock(side_effect=AssertionError("an unscoped refresh must not read goals"))
    monkeypatch.setattr(goal_repository, "list_goals", list_goals)
    principal = principal_id and TrustPrincipal(principal_id=principal_id, principal_type=PrincipalType.SERVICE)
    tokens = set_runtime_context(None, "high_risk", trust_principal=principal)
    try:
        manager, _ = await _default_sources_manager(monkeypatch, calendar=calendar)
    finally:
        reset_runtime_context(tokens)
    ctx = manager.get_context()
    decision, mock_ws = await _deliver_unscheduled(ctx)
    assert (decision.action, decision.reason) == (InterventionAction.act, "available_capacity")
    mock_ws.broadcast.assert_called_once()
    assert (ctx.data_quality, ctx.decision_quality, ctx.observer_confidence) == (quality, "good", "grounded")
    assert ctx.data_quality_reason == (None if quality == "good" else "source_degraded:calendar")
    assert ctx.active_goals_summary == ""
    list_goals.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,principal", [
    ({"service_id": "service:strategist"}, TrustPrincipal(
        principal_id="service:scheduler:strategist_tick", principal_type=PrincipalType.SERVICE)),
    ({"owner_principal_id": "operator"}, None),
    ({"service_id": "service:unregistered"}, None),
    ({"owner_principal_id": "operator", "owner_session_id": "root"},
     TrustPrincipal(principal_id="operator", principal_type=PrincipalType.OPERATOR,
                    operator_session_id="root", revoked=True)),
], ids=["goals_read_raises", "half_an_owner_scope", "unregistered_service", "revoked_principal"])
async def test_a_failed_goals_read_or_an_invalid_scope_still_defers(async_db, monkeypatch, scope, principal):
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.goals.repository import goal_repository

    monkeypatch.setattr(goal_repository, "list_goals", AsyncMock(side_effect=RuntimeError("goals")))
    tokens = set_runtime_context(None, "high_risk", trust_principal=principal)
    try:
        _, ctx = await _default_sources_manager(monkeypatch, **scope)
    finally:
        reset_runtime_context(tokens)
    assert (ctx.data_quality, ctx.data_quality_reason, ctx.observer_confidence) == (
        "degraded", "source_degraded:goals", "partial")
    decision, mock_ws = await _deliver_unscheduled(ctx)
    assert (decision.action, decision.reason) == (InterventionAction.defer, "degraded_observer_state")
    mock_ws.broadcast.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("results,quality,reason", [
    ({"git": RuntimeError("git")}, "degraded", "source_error:git"),
    ({"git": RuntimeError("git"), "calendar": CALENDAR_FAILED}, "degraded",
     "source_error:git,source_degraded:calendar"),
    ({"calendar": {**CALENDAR_FAILED, "observer_inactive": True}}, "degraded", "source_degraded:calendar"),
    # Nothing was read, so the goals left out are no evidence that anything works.
    ({"time": RuntimeError("time"), "git": RuntimeError("git")}, "stale", "source_error:time,source_error:git"),
], ids=["git_error", "git_and_calendar", "observer_blocked_mid_refresh", "every_read_source_failed"])
async def test_goals_left_out_by_design_never_hide_a_real_failure(async_db, monkeypatch, results, quality, reason):
    from src.observer.sources.goal_source import gather_goals

    ctx = (await _refreshed_context(monkeypatch, **results, goals=await gather_goals())).get_context()
    assert (ctx.data_quality, ctx.decision_quality, ctx.data_quality_reason) == (quality, quality, reason)
    decision, mock_ws = await _deliver_unscheduled(ctx)
    assert (decision.action, decision.reason) == (
        InterventionAction.defer,
        "low_observer_confidence" if quality == "stale" else "degraded_observer_state",
    )
    mock_ws.broadcast.assert_not_called()


@pytest.mark.asyncio
async def test_goals_stay_inside_the_scope_that_read_them(async_db, monkeypatch):
    from src.goals.repository import goal_repository

    monkeypatch.setattr(goal_repository, "list_goals", AsyncMock(
        return_value=[SimpleNamespace(domain="work", title="Private launch")]))
    owner = {"owner_principal_id": "operator", "owner_session_id": "root"}
    manager, scoped = await _default_sources_manager(monkeypatch, **owner)
    await manager.refresh()
    assert "Private launch" in scoped.active_goals_summary
    assert "Private launch" in manager.get_context(**owner).active_goals_summary
    assert manager.get_context().active_goals_summary == ""
    other = manager.get_context(owner_principal_id="other", owner_session_id="other-root")
    assert (other.active_goals_summary, other.data_quality_reason) == ("", "unscoped_fallback")
    # The fallback is only a label: confidence, which chat reads, comes from the sources that were read.
    assert other.observer_confidence == "grounded"


@pytest.mark.asyncio
async def test_a_switch_to_focus_while_a_message_is_prepared_decides_that_message(async_db, monkeypatch):
    """A refresh replaces the context the delivery started with, so it must not decide on the old one."""
    manager, _ = await _default_sources_manager(monkeypatch)

    async def refresh_then_focus(*_args, **_kwargs):
        await manager.refresh()
        manager.update_interruption_mode("focus")
        raise RuntimeError("no guidance")

    patches, mock_cm, mock_ws, _iq = _patch_deps(manager.get_context())
    mock_cm.get_context.side_effect = manager.get_context
    patches.append(patch("src.memory.procedural_guidance.load_procedural_memory_guidance", refresh_then_focus))
    for p in patches:
        p.start()
    try:
        decision = await deliver_or_queue(WSResponse(
            type="proactive", content="Review the launch notes.", intervention_type="advisory", urgency=2))
    finally:
        for p in reversed(patches):
            p.stop()
    assert (decision.action, decision.reason) == (InterventionAction.bundle, "focus_mode")
    mock_ws.broadcast.assert_not_called()

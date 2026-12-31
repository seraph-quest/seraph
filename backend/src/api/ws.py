import asyncio
import contextvars
import json
import uuid
import logging
from threading import Event
from contextlib import aclosing, contextmanager, suppress

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from smolagents import ActionStep, ToolCall, FinalAnswerStep

from config.settings import settings
from src.approval.exceptions import ApprovalRequired
from src.approval.repository import approval_repository
from src.approval.runtime import (
    get_current_approval_mode,
    reset_runtime_context,
    reset_runtime_operator,
    set_runtime_context,
    set_runtime_operator,
)
from src.model_fabric.own_server_stream_tools import (
    reset_own_server_stream_delta_callback,
    set_own_server_stream_delta_callback,
)
from src.model_fabric.near_attestation_policy import StreamVerificationState
from src.model_fabric.near_tee import (
    AttestedStreamEvent,
    reset_attested_stream_event_callback,
    set_attested_stream_event_callback,
)
from src.auth.cancellation import RuntimeRevokedError, reset_revocation_guard, set_revocation_guard
from src.agent.exceptions import ClarificationRequired
from src.agent.direct_chat import (
    append_ui_context_instructions,
    direct_chat_turn_timeout,
    own_server_failure_fields,
    route_block_frame_fields,
    route_error_from,
    run_direct_local_chat,
    should_use_direct_local_chat,
    stream_direct_local_chat,
)
from src.agent.factory import build_agent
from src.agent.onboarding import create_onboarding_agent
from src.agent.session import (
    MessageIngressConflictError,
    SessionNotFoundError,
    SessionOwnerMismatchError,
    session_manager,
)
from src.audit.formatting import format_tool_call_summary
from src.audit.runtime import log_agent_run_event
from src.audit.repository import audit_repository
from src.api.profile import get_or_create_profile, mark_onboarding_complete, reset_onboarding
from src.api.chat import (
    ChatAuthorityError,
    chat_stream_uncertain_message,
    chat_timeout_message,
    ChatIngressValidationError,
    _bind_chat_principal,
    build_chat_ingress_envelope,
    assistant_message_id_for_ingress,
    chat_assistant_metadata,
    chat_ingress_metadata,
    log_chat_ingress_event,
    _approval_transport_metadata,
    validate_chat_ingress_identity,
    validate_chat_message,
)
from src.conversation.identity import ConversationIdentityError
from src.auth.middleware import authenticate_websocket, is_auth_storage_busy
from src.auth.coach_phone import CoachPhoneOperator, coach_phone_inference, require_current_coach_phone_owner
from src.auth.service import (
    AuthFailure,
    auth_enabled,
    local_no_login_active,
    authenticate_websocket_session,
    bind_operator_principal,
)
from src.db.engine import get_session
from src.utils.clock import get_clock
from src.guardian.state import build_guardian_state
from src.security.trust_contract import TrustPrincipal
from src.models.schemas import ChatIngressEnvelope, WSMessage, WSResponse
from src.operators.local_codex import ExternalAgentRuntimeRemovedError
from src.scheduler.connection_manager import ws_manager
from src.tools.policy import get_current_tool_policy_mode
from src.vault.redaction import redact_secrets_for_streaming_snapshot, redact_secrets_in_text
from src.vlm_runtime import direct_local_chat_route_error
from src.runtime_plugins.cutover import legacy_turns
from src.runtime_plugins.agent_turns import (AGENT_LOOP_DOMAIN, CordisTurn, TurnBlocked, enter_chat_route,
                                             chat_runtime_status_text, chat_runtime_unavailable_message, current_chat_route,
                                             replayed_ingress_is_duplicate, turn_blocked_message,
                                             turn_failure_reason)
from src.work_board.repository import BoardError
from src.llm_runtime import (
    _finish_request,
    _mark_request_timed_out,
    _register_request,
    request_provider_contacted,
    reset_current_llm_request_id,
    set_current_llm_request_id,
)
from src.model_fabric import NoCompliantModelRouteError

logger = logging.getLogger(__name__)

router = APIRouter()


_DONE = object()  # sentinel for queue completion
_DELTA = object()  # sentinel for live streamed text delta
_INTERRUPTED_TURN_MESSAGE = (
    "Response interrupted because the browser connection closed before Seraph could finish. "
    "Please send that turn again."
)


def _ws_lineage_kwargs(
    session_id: str,
    operator,
    ingress: ChatIngressEnvelope | None = None,
    *,
    message_id: str | None = None,
    degraded_state: str | None = None,
) -> dict:
    """Return the shared canonical identity fields for every WS frame."""
    operator_session_id = ingress.operator_session_id if ingress is not None else operator.session_id
    device_id = ingress.device_id if ingress is not None else f"web-operator-session:{operator_session_id}"
    correlation_id = ingress.correlation_id if ingress is not None else f"chat:{session_id}"
    causation_id = ingress.message_id if ingress is not None else None
    return {
        "conversation_id": ingress.conversation_id if ingress is not None else session_id,
        "thread_id": ingress.thread_id if ingress is not None else session_id,
        "message_id": message_id,
        "owner_principal_id": (
            ingress.principal_id
            if ingress is not None
            else getattr(getattr(operator, "principal", None), "principal_id", None)
        ),
        "operator_session_id": operator_session_id,
        "device_id": device_id,
        "channel": "web",
        "transport": "websocket",
        "correlation_id": correlation_id,
        "causation_id": causation_id,
        "attachment_refs": ingress.attachment_refs if ingress is not None else [],
        "degraded_state": degraded_state,
    }


class _DirectStreamOutcomeUncertain(Exception):
    """A remote stream failed without a confirmed complete response."""


class _AttestedStreamReceiptFailed(Exception):
    """An attested plaintext SSE stream failed terminal receipt verification."""

    def __init__(self, reason_code: str, terminal: AttestedStreamEvent | None = None) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.terminal = terminal


def _dump_ws_response(
    response: WSResponse,
    *,
    attestation_event: AttestedStreamEvent | None = None,
) -> str:
    """Serialize ``WSResponse``, attaching attestation verification fields only when active."""
    if attestation_event is None:
        return response.model_dump_json()
    payload = response.model_dump()
    payload.update(attestation_event.to_wire_fields())
    return json.dumps(payload)


class _OperatorSessionRevoked(Exception):
    """The authenticated operator lost authority during a live turn."""


async def _await_authorized(awaitable, revoked_event: asyncio.Event, *, timeout: float | None = None):
    """Await work while allowing session revocation to cancel the work."""
    work_task = asyncio.ensure_future(awaitable)
    revoked_task = asyncio.create_task(revoked_event.wait(), name="operator-revocation-wait")
    try:
        wait_kwargs = {"return_when": asyncio.FIRST_COMPLETED}
        if timeout is None:
            done, _ = await get_clock().wait({work_task, revoked_task}, **wait_kwargs)
        else:
            done, _ = await get_clock().wait({work_task, revoked_task}, timeout=timeout, **wait_kwargs)
            if not done:
                work_task.cancel()
                with suppress(asyncio.CancelledError):
                    await work_task
                raise asyncio.TimeoutError
        if revoked_task in done and revoked_event.is_set():
            work_task.cancel()
            with suppress(asyncio.CancelledError):
                await work_task
            raise _OperatorSessionRevoked
        return await work_task
    finally:
        if not work_task.done():
            work_task.cancel()
            with suppress(asyncio.CancelledError):
                await work_task
        if not revoked_task.done():
            revoked_task.cancel()
            with suppress(asyncio.CancelledError):
                await revoked_task


async def watch_operator_session(
    websocket,
    session_id: str | None,
    revoked_event: asyncio.Event,
    revocation_guard: Event,
) -> None:
    """Poll the authenticated session and close a socket after revocation/expiry.

    The watcher uses the server-issued session identity so a normal bearer-token
    refresh can replace the session without interrupting an accepted socket.
    Explicit revocation still terminates the socket through the replacement
    chain's terminal row.
    """
    if not session_id:
        return
    poll_seconds = max(float(settings.operator_auth_revocation_poll_seconds), 0.25)
    while True:
        await get_clock().sleep(poll_seconds)
        try:
            await authenticate_websocket_session(session_id, touch=False)
        except AuthFailure as exc:
            revoked_event.set()
            revocation_guard.set()
            with suppress(Exception):
                await websocket.close(code=4401, reason=exc.code)
            return
        except Exception:
            # Losing the auth-store connection is an authorization failure. Do
            # not leave an already accepted socket usable while revocation
            # state is unavailable.
            logger.exception("WebSocket operator-session validation failed; closing fail-closed")
            revoked_event.set()
            revocation_guard.set()
            with suppress(Exception):
                await websocket.close(code=1011, reason="auth_state_unavailable")
            return


async def watch_coach_phone_pairing(
    websocket,
    operator: CoachPhoneOperator,
    revoked_event: asyncio.Event,
    revocation_guard: Event,
) -> None:
    """Poll the paired iPhone authority independently of browser login expiry."""
    poll_seconds = max(float(settings.operator_auth_revocation_poll_seconds), 0.25)
    while True:
        await get_clock().sleep(poll_seconds)
        try:
            async with get_session() as db:
                await require_current_coach_phone_owner(db, operator)
        except AuthFailure as exc:
            revoked_event.set()
            revocation_guard.set()
            with suppress(Exception):
                await websocket.close(code=4401, reason=exc.code)
            return
        except Exception:
            logger.exception("WebSocket phone-pairing validation failed; closing fail-closed")
            revoked_event.set()
            revocation_guard.set()
            with suppress(Exception):
                await websocket.close(code=1011, reason="auth_state_unavailable")
            return


@contextmanager
def _ws_inference_ctx(operator):
    if isinstance(operator, CoachPhoneOperator):
        with coach_phone_inference(operator):
            yield
    else:
        yield


async def _authorized_with_timeout(
    awaitable,
    revoked_event: asyncio.Event,
    *,
    timeout: float,
):
    """Keep a concrete timeout boundary while cleaning up on patched/cancelled waits."""
    authorized_task = asyncio.create_task(
        _await_authorized(awaitable, revoked_event),
        name="operator-authorized-work",
    )
    try:
        return await get_clock().wait_for(authorized_task, timeout=timeout)
    except BaseException:
        if not authorized_task.done():
            authorized_task.cancel()
            with suppress(asyncio.CancelledError):
                await authorized_task
        raise


def _format_tool_step(step_name: str, arguments: dict, specialist_names: set[str]) -> str:
    """Format a tool call step for WS display."""
    return format_tool_call_summary(step_name, arguments, specialist_names)


def _run_agent_to_queue(runner, message: str, queue: asyncio.Queue, loop: asyncio.AbstractEventLoop):
    """Run the loop with streaming, pushing each step into an asyncio queue.

    ``runner`` is a Cordis turn's step executor (#1108) or, on the legacy owner, the agent itself.
    """
    try:
        for step in runner.run(message, stream=True):
            loop.call_soon_threadsafe(queue.put_nowait, step)
    except Exception as exc:
        # Surface a wrapped route denial as itself so the operator sees the
        # specific blocked reason instead of a generic generation failure.
        loop.call_soon_threadsafe(queue.put_nowait, route_error_from(exc) or exc)
    finally:
        loop.call_soon_threadsafe(queue.put_nowait, _DONE)


async def _settle_cordis_reply(turn, session_id, content, message_id, metadata_json, *, direct=False,
                               timed_out=False) -> str | None:
    """Settle a Cordis turn with its reply row; returns None, or the reason nothing was adopted."""
    if direct:
        try:
            await turn.decide_direct(content)
        except TurnBlocked as exc:
            await turn.settle("blocked", reason=exc.reason_code)
            return exc.reason_code
    settled = await turn.settle(
        "blocked" if timed_out else "succeeded", reason="agent_turn_timed_out" if timed_out else None,
        message={"session_id": session_id, "role": "assistant", "content": content,
                 "message_id": message_id or uuid.uuid4().hex, "metadata_json": metadata_json})
    return None if settled else (turn.blocked_reason or "agent_turn_settlement_refused")


def _settle_cordis_clarification(turn):
    """The clarification row is the turn's settlement: blocked, no effect."""
    async def write(session_id, role, content, *, metadata_json=None, message_id=None):
        await turn.settle("blocked", reason="clarification_required",
                          message={"session_id": session_id, "role": role, "content": content,
                                   "message_id": message_id or uuid.uuid4().hex, "metadata_json": metadata_json})
    return write


async def _build_agent(
    session_id: str,
    message: str,
    *,
    owner_principal_id: str | None = None,
    owner_session_id: str | None = None,
    trust_principal: TrustPrincipal | None = None,
):
    """Build the appropriate agent (onboarding vs normal) for this request.

    Returns (agent, is_onboarding, specialist_names).
    """
    profile = await get_or_create_profile()

    if not profile.onboarding_completed:
        return create_onboarding_agent(message), True, set()

    try:
        guardian_state = await get_clock().wait_for(
            build_guardian_state(
                session_id=session_id,
                user_message=message,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                trust_principal=trust_principal,
            ),
            timeout=max(float(settings.guardian_state_timeout_seconds), 0.5),
        )
    except Exception:
        logger.warning(
            "Guardian state unavailable for websocket chat; continuing with minimal agent context",
            exc_info=True,
        )
        return build_agent(), False, set()
    agent = build_agent(guardian_state=guardian_state)
    specialist_names = (
        set(agent.managed_agents.keys())
        if hasattr(agent, "managed_agents") and agent.managed_agents
        else set()
    )
    return agent, False, specialist_names


@router.websocket("/work-board/events")
async def websocket_work_board_events(websocket: WebSocket):
    """Authenticated, owner-scoped work-board event stream.

    The browser must use the HTTP board snapshot as its state authority.  This
    socket only carries safe event metadata and a bounded cursor-gap marker.
    """
    try:
        operator = await authenticate_websocket(websocket)
    except AuthFailure as exc:
        await websocket.close(code=4401, reason=exc.code)
        return
    except Exception as exc:
        if not is_auth_storage_busy(exc):
            raise
        # 1013 "try again later": clients reconnect instead of signing out.
        await websocket.close(code=1013, reason="auth_storage_busy")
        return
    try:
        after = int(websocket.query_params.get("after", "0") or "0")
    except (TypeError, ValueError):
        await websocket.close(code=4400, reason="invalid_cursor")
        return
    if after < 0:
        await websocket.close(code=4400, reason="invalid_cursor")
        return

    await websocket.accept()
    queue = ws_manager.connect_work_board(
        websocket,
        owner_principal_id=operator.principal.principal_id,
        operator_session_id=operator.session_id,
    )
    auth_revoked = asyncio.Event()
    revocation_guard = Event()
    auth_session_id = operator.session_id if (auth_enabled() or local_no_login_active()) else None
    revocation_task = asyncio.create_task(
        watch_operator_session(websocket, auth_session_id, auth_revoked, revocation_guard),
        name=f"work-board-auth-watch:{operator.session_id[:8]}",
    )
    last_event_id = after
    delivered_event_ids: set[int] = set()
    disconnect_task: asyncio.Task | None = None
    event_task: asyncio.Task | None = None
    try:
        from src.api.work_board import _event_payload, repository as work_board_repository
        from src.work_board.contracts import WorkBoardOwner

        owner = WorkBoardOwner(
            principal_id=operator.principal.principal_id,
            session_id=operator.session_id,
        )

        async def _send_persisted_event(event, *, allow_backfill: bool = False) -> None:
            """Send one replay event while suppressing cursor duplicates.

            ``event_id`` is global across owners. A committed event for this
            owner can therefore arrive after a later owner-visible event was
            already queued. In that case a bounded replay may send the late
            event without moving the reconnect cursor backwards.
            """
            nonlocal last_event_id
            payload = _event_payload(event)
            event_id = payload.get("event_id")
            if type(event_id) is int:
                if event_id in delivered_event_ids:
                    return
                if event_id <= last_event_id:
                    if not allow_backfill:
                        return
                    await websocket.send_json(payload)
                    if len(delivered_event_ids) >= 512:
                        delivered_event_ids.clear()
                    delivered_event_ids.add(event_id)
                    return
                # The monotonic cursor makes the set naturally redundant for
                # ordered pages, but bounding it protects long-lived sockets
                # if a transport delivers out-of-order duplicates.
                if len(delivered_event_ids) >= 512:
                    delivered_event_ids.clear()
                delivered_event_ids.add(event_id)
                last_event_id = event_id
            await websocket.send_json(payload)

        async def _replay_persisted_events(
            replay_after: int,
            *,
            allow_backfill: bool = False,
        ) -> bool:
            """Replay committed owner/session events in ascending cursor order.

            Post-commit publishers can enqueue event 12 before event 11 even
            though both rows are committed. Replaying from the last delivered
            cursor before accepting a jumped live event gives the socket the
            persisted order. A late lower event can use a one-event lookback
            and be delivered as a backfill without rewinding the cursor.
            """
            nonlocal last_event_id
            replay_cursor = replay_after
            while True:
                async with get_session() as db:
                    page = await work_board_repository.list_events(
                        db,
                        owner,
                        after=replay_cursor,
                        limit=100,
                    )
                if page.gap:
                    gap_cursor = int(page.last_event_id or last_event_id)
                    if gap_cursor > last_event_id:
                        await websocket.send_json(
                            {"type": "cursor_gap", "last_event_id": gap_cursor}
                        )
                        last_event_id = gap_cursor
                    return False
                for event in page.events:
                    await _send_persisted_event(event, allow_backfill=allow_backfill)
                if not page.events or len(page.events) < 100:
                    return True
                next_cursor = next(
                    (
                        int(event.event_id)
                        for event in reversed(page.events)
                        if type(event.event_id) is int
                    ),
                    replay_cursor,
                )
                if next_cursor <= replay_cursor:
                    # Defensive stop against a malformed repository page; do
                    # not spin forever while holding an authenticated socket.
                    return True
                replay_cursor = next_cursor

        await _replay_persisted_events(after)

        async def _send_live_event(payload: dict) -> None:
            """Reconcile a queued event before advancing the live cursor."""
            nonlocal last_event_id
            event_id = payload.get("event_id")
            if type(event_id) is not int:
                await websocket.send_json(payload)
                return
            if event_id in delivered_event_ids:
                return
            if event_id > last_event_id:
                if event_id != last_event_id + 1:
                    if not await _replay_persisted_events(last_event_id):
                        return
                if event_id in delivered_event_ids:
                    return
                await websocket.send_json(payload)
                if len(delivered_event_ids) >= 512:
                    delivered_event_ids.clear()
                delivered_event_ids.add(event_id)
                last_event_id = event_id
                return

            # The publisher delivered a lower ID after a later one. Replay
            # from just before it so the committed owner/session row can be
            # sent safely; the reconnect cursor remains monotonic.
            if not await _replay_persisted_events(max(event_id - 1, 0), allow_backfill=True):
                return
            if event_id in delivered_event_ids:
                return
            await websocket.send_json(payload)
            if len(delivered_event_ids) >= 512:
                delivered_event_ids.clear()
            delivered_event_ids.add(event_id)

        # A WebSocket server does not learn that an idle browser went away
        # until it reads the ASGI receive channel.  Keep that read pending
        # alongside the board queue so a client close promptly reaches the
        # common unregister path below.  Without this task an idle socket can
        # remain in the manager's binding and queue maps indefinitely.
        disconnect_task = asyncio.create_task(
            websocket.receive(),
            name="work-board-disconnect-wait",
        )
        while True:
            event_task = asyncio.create_task(queue.get(), name="work-board-event-wait")
            wait_set = {event_task, disconnect_task}
            if auth_session_id:
                wait_set.add(revocation_task)
            done, _ = await get_clock().wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
            if revocation_task in done and auth_revoked.is_set():
                event_task.cancel()
                with suppress(asyncio.CancelledError):
                    await event_task
                event_task = None
                return
            if disconnect_task in done:
                event_task.cancel()
                with suppress(asyncio.CancelledError):
                    await event_task
                event_task = None
                try:
                    message = disconnect_task.result()
                except WebSocketDisconnect:
                    return
                if isinstance(message, dict) and message.get("type") == "websocket.disconnect":
                    return
                # Client messages are not part of this read-only event
                # stream.  Ignore one and keep observing the channel.
                disconnect_task = asyncio.create_task(
                    websocket.receive(),
                    name="work-board-disconnect-wait",
                )
                continue
            payload = await event_task
            event_task = None
            if payload.get("type") == "cursor_gap":
                gap_cursor = int(payload.get("last_event_id") or last_event_id)
                if gap_cursor > last_event_id:
                    await websocket.send_json(payload)
                    last_event_id = gap_cursor
                continue
            await _send_live_event(payload)
    except WebSocketDisconnect:
        logger.info("Work-board websocket client disconnected")
    except BoardError as exc:
        with suppress(Exception):
            await websocket.close(code=4400, reason=exc.code)
    except Exception:
        logger.exception("Work-board websocket failed")
        with suppress(Exception):
            await websocket.close(code=1011, reason="work_board_event_stream_unavailable")
    finally:
        for pending_task in (event_task, disconnect_task):
            if pending_task is not None and not pending_task.done():
                pending_task.cancel()
        for pending_task in (event_task, disconnect_task):
            if pending_task is not None:
                with suppress(asyncio.CancelledError, Exception):
                    await pending_task
        ws_manager.disconnect_work_board(websocket)
        if not revocation_task.done():
            revocation_task.cancel()
            with suppress(asyncio.CancelledError):
                await revocation_task


@router.websocket("/chat")
async def websocket_chat(websocket: WebSocket):
    """WebSocket endpoint for streaming chat responses."""
    try:
        operator = await authenticate_websocket(websocket)
    except AuthFailure as exc:
        await websocket.close(code=4401, reason=exc.code)
        return
    except Exception as exc:
        if not is_auth_storage_busy(exc):
            raise
        # 1013 "try again later": clients reconnect instead of signing out.
        await websocket.close(code=1013, reason="auth_storage_busy")
        return
    await websocket.accept()
    ws_manager.connect(
        websocket,
        owner_principal_id=operator.principal.principal_id,
        operator_session_id=operator.session_id,
    )
    flush_task: asyncio.Task[None] | None = None
    auth_revoked = asyncio.Event()
    revocation_guard = Event()
    auth_session_id = operator.session_id if (auth_enabled() or local_no_login_active()) else None

    revocation_task = asyncio.create_task(
        watch_coach_phone_pairing(websocket, operator, auth_revoked, revocation_guard)
        if isinstance(operator, CoachPhoneOperator)
        else watch_operator_session(websocket, auth_session_id, auth_revoked, revocation_guard),
        name=f"ws-auth-watch:{operator.session_id[:8]}",
    )
    _seq = 0
    active_turn_session_id: str | None = None
    active_turn_ingress: ChatIngressEnvelope | None = None
    active_turn_completed = True
    # The Cordis turn owner of the active ingress (#1019); None on the legacy loop.
    active_cordis_turn: CordisTurn | None = None
    # A legacy turn holds the agent-loop drain gate until it ends (#1019 cutover).
    legacy_turn_held = False
    revocation_guard_token = None

    def _next_seq() -> int:
        nonlocal _seq
        _seq += 1
        return _seq

    async def _record_interrupted_turn() -> None:
        nonlocal active_turn_completed
        if active_turn_completed or not active_turn_session_id:
            return
        active_turn_completed = True
        with suppress(Exception):
            if active_cordis_turn is not None:
                # The turn owner is the only writer: cancel, then one fenced interrupted row.
                message_id = (assistant_message_id_for_ingress(active_turn_ingress, suffix="interrupted")
                              if active_turn_ingress is not None else uuid.uuid4().hex)
                await active_cordis_turn.interrupt({
                    "session_id": active_turn_session_id, "role": "assistant", "content": _INTERRUPTED_TURN_MESSAGE,
                    "message_id": message_id,
                    "metadata_json": chat_assistant_metadata(active_turn_ingress, message_id=message_id,
                                                             degraded_state="connection_interrupted")
                    if active_turn_ingress is not None else None})
                return
            if active_turn_ingress is not None:
                message_id = assistant_message_id_for_ingress(active_turn_ingress, suffix="interrupted")
                await session_manager.add_message(
                    active_turn_session_id,
                    "assistant",
                    _INTERRUPTED_TURN_MESSAGE,
                    metadata_json=chat_assistant_metadata(
                        active_turn_ingress,
                        message_id=message_id,
                        degraded_state="connection_interrupted",
                    ),
                    message_id=message_id,
                )
            else:
                await session_manager.add_message(active_turn_session_id, "assistant", _INTERRUPTED_TURN_MESSAGE)

    async def _ensure_operator_active() -> None:
        if auth_revoked.is_set():
            raise _OperatorSessionRevoked

    # Send welcome message if user hasn't completed onboarding
    try:
        profile = await get_or_create_profile()
        if not profile.onboarding_completed:
            await websocket.send_text(
                WSResponse(
                    type="proactive",
                    content=(
                        "Hi, I'm Seraph. Before I start helping, I'd like to ask a few short questions "
                        "about you and what matters most to you. "
                        "Until we're done, I can only work on your profile and priorities. "
                        "If you'd rather jump straight in, just say so and I'll skip the questions."
                    ),
                    intervention_type="advisory",
                    seq=_next_seq(),
                ).model_dump_json()
            )
        elif not isinstance(operator, CoachPhoneOperator):
            async def _flush_queued_briefings() -> None:
                from src.observer.delivery import deliver_queued_bundle

                try:
                    await deliver_queued_bundle()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("Failed to flush queued briefings on WebSocket connect", exc_info=True)

            from src.utils.background import track_task as _track_ws_task

            flush_task = _track_ws_task(
                _flush_queued_briefings(),
                name=f"ws-briefing-flush:{operator.session_id[:8]}",
            )
    except Exception as e:
        logger.warning("Failed to send welcome message: %s", e)

    try:
        while True:
            if legacy_turn_held:
                legacy_turns.leave(AGENT_LOOP_DOMAIN)
                legacy_turn_held = False
            await _ensure_operator_active()
            raw = await websocket.receive_text()
            if isinstance(operator, CoachPhoneOperator):
                try:
                    async with get_session() as db:
                        await require_current_coach_phone_owner(db, operator)
                except AuthFailure:
                    auth_revoked.set()
                    revocation_guard.set()
                    raise _OperatorSessionRevoked
                except Exception:
                    logger.exception("WebSocket phone-pairing refresh failed; closing fail-closed")
                    auth_revoked.set()
                    revocation_guard.set()
                    raise _OperatorSessionRevoked
            elif auth_session_id:
                try:
                    operator = await authenticate_websocket_session(operator.session_id, touch=True)
                except AuthFailure:
                    auth_revoked.set()
                    revocation_guard.set()
                    raise _OperatorSessionRevoked
                except Exception:
                    logger.exception("WebSocket operator-session refresh failed; closing fail-closed")
                    auth_revoked.set()
                    revocation_guard.set()
                    raise _OperatorSessionRevoked
                ws_manager.bind_operator(
                    websocket,
                    owner_principal_id=operator.principal.principal_id,
                    operator_session_id=operator.session_id,
                )
            try:
                data = json.loads(raw)
                ws_msg = WSMessage(**data)
            except Exception as e:
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        content=f"Invalid message: {e}",
                        reason="chat_message_invalid" if isinstance(e, ValueError) else None,
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue

            if ws_msg.type == "ping":
                await _ensure_operator_active()
                await websocket.send_text(
                    WSResponse(type="pong", content="pong").model_dump_json()
                )
                from src.runtime_plugins.coach_seam import coach_seam

                if coach_seam.evaluate() is None:
                    from starlette.websockets import WebSocketState
                    from src.coach.checkin_delivery import CockpitHandoff
                    from src.coach.journal import CoachImportConflict, CoachJournalAccessDenied
                    from src.observer.manager import context_manager
                    from src.runtime_plugins.capability_seams import CapabilityUnavailable

                    try:
                        journal = coach_seam.journal()
                        reminder = await journal.reserve_held_checkin(operator)
                        if reminder is not None:
                            # Only this authenticated socket gets the generic notice.
                            # Before a write is attempted we can safely release it.
                            if (
                                websocket.client_state is not WebSocketState.CONNECTED
                                or websocket.application_state is not WebSocketState.CONNECTED
                                or not context_manager.held_presence_available()
                            ):
                                await journal.finish_cockpit_checkin(operator, reminder, CockpitHandoff.not_started)
                            else:
                                try:
                                    await websocket.send_text(WSResponse(
                                        type="proactive",
                                        intervention_type="coach_checkin",
                                        content=f"Your {reminder.kind.value} Coach check-in is ready.",
                                        urgency=1,
                                    ).model_dump_json())
                                except Exception:
                                    # ASGI may have accepted bytes before reporting failure.
                                    await journal.finish_cockpit_checkin(operator, reminder, CockpitHandoff.ambiguous)
                                    raise
                                else:
                                    await journal.finish_cockpit_checkin(operator, reminder, CockpitHandoff.sent)
                    except (AuthFailure, CapabilityUnavailable, CoachImportConflict, CoachJournalAccessDenied):
                        pass
                continue

            if ws_msg.type == "skip_onboarding":
                await _ensure_operator_active()
                await mark_onboarding_complete()
                await websocket.send_text(
                    WSResponse(
                        type="final",
                        content=(
                            "Onboarding skipped. "
                            "The full workspace is now available. What do you want me to help you do?"
                        ),
                        reason="onboarding_skipped",
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue

            if ws_msg.type != "resume_message":
                try:
                    validate_chat_message(ws_msg.message)
                    validate_chat_ingress_identity(
                        client_message_id=ws_msg.message_id,
                        idempotency_key=ws_msg.idempotency_key,
                    )
                except ChatIngressValidationError as exc:
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(
                            type="error",
                            content=exc.message,
                            reason=exc.code,
                            seq=_next_seq(),
                        ).model_dump_json()
                    )
                    continue

            if ws_msg.session_id is not None and not ws_msg.session_id.strip():
                active_turn_completed = True
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        content="Chat session id must not be blank.",
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue

            try:
                session = await session_manager.get_for_ingress(
                    ws_msg.session_id,
                    owner_principal_id=operator.principal.principal_id,
                )
                ws_manager.bind_conversation(websocket, session.id)
            except SessionNotFoundError as exc:
                active_turn_session_id = exc.session_id
                active_turn_completed = True
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        content="This chat session was not found.",
                        session_id=exc.session_id,
                        reason="chat_session_not_found",
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue
            except SessionOwnerMismatchError as exc:
                active_turn_session_id = exc.session_id
                active_turn_completed = True
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        content="This conversation belongs to another operator.",
                        session_id=exc.session_id,
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue
            try:
                chat_principal = _bind_chat_principal(
                    session.id,
                    principal=bind_operator_principal(operator, session.id),
                )
            except ChatAuthorityError as exc:
                active_turn_session_id = session.id
                active_turn_completed = True
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        content=exc.message,
                        session_id=session.id,
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue
            # The agent-loop owner row decides the loop; a blocked Cordis owner never falls
            # back. Readiness, the direct-route preflight and turn admission all precede the
            # user-row reservation, so a refused message is never a duplicate on retry.
            chat_status, chat_loop, legacy_turn_held = await enter_chat_route()
            if active_cordis_turn is not None:
                # #1096: the previous turn is over (its resume text is already scrubbed).
                active_cordis_turn.sensitive.clear()
            active_cordis_turn = None
            if chat_loop == "blocked":
                active_turn_completed = True
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        content=chat_runtime_unavailable_message(chat_status),
                        session_id=session.id,
                        reason=chat_status["reason"],
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue

            async def _admit_cordis_turn(message_id: str) -> bool:
                """Admit the turn before the reservation; False means a refusal frame was sent.
                A replayed message leaves no turn, and the reservation answers the duplicate."""
                nonlocal active_cordis_turn, active_turn_completed
                admit_profile = await get_or_create_profile()
                onboarding = not admit_profile.onboarding_completed
                runtime_path = "onboarding_agent" if onboarding else "chat_agent"
                direct = should_use_direct_local_chat(ws_msg.message, runtime_path=runtime_path,
                                                      is_onboarding=onboarding)
                reason = None
                if direct and (route_error := await direct_local_chat_route_error(runtime_path=runtime_path)):
                    safe_error = await redact_secrets_in_text(route_error)
                    await log_agent_run_event(
                        session_id=session.id,
                        transport="websocket",
                        is_onboarding=onboarding,
                        outcome="failed",
                        policy_mode=get_current_tool_policy_mode(),
                        details={"duration_ms": 0, "message_length": len(ws_msg.message), "error": safe_error,
                                 "runtime": "direct-openrouter-chat", "failure_stage": "route_preflight"},
                    )
                    content = safe_error
                else:
                    try:
                        turn, _replayed = await CordisTurn.admit(
                            operator=operator, conversation_session_id=session.id, message_id=message_id,
                            profile="direct" if direct else ("onboarding" if onboarding else "agent"),
                            timeout_seconds=min(settings.agent_chat_timeout, 60) if direct
                            else settings.agent_chat_timeout)
                        active_cordis_turn = turn
                        return True
                    except TurnBlocked as exc:
                        reason, content = exc.reason_code, turn_blocked_message(exc.reason_code)
                active_turn_completed = True
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        content=content,
                        session_id=session.id,
                        reason=reason,
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                return False

            async def _cordis_blocked(reason: str) -> None:
                if active_cordis_turn is not None:
                    await active_cordis_turn.settle("blocked", reason=reason)

            async def _cordis_profile_changed(expected: set[str]) -> bool:
                if active_cordis_turn is None or active_cordis_turn.profile in expected:
                    return False
                await _cordis_blocked("agent_turn_profile_changed")
                await websocket.send_text(
                    WSResponse(type="error", content=turn_blocked_message("agent_turn_profile_changed"),
                               session_id=session.id,
                               reason="agent_turn_profile_changed", seq=_next_seq()).model_dump_json()
                )
                return True

            ingress = None
            if ws_msg.type != "resume_message":
                try:
                    ingress = build_chat_ingress_envelope(
                        message=ws_msg.message,
                        session_id=session.id,
                        principal=chat_principal,
                        operator_session_id=operator.session_id,
                        transport="websocket",
                        client_message_id=ws_msg.message_id,
                        idempotency_key=ws_msg.idempotency_key,
                        attachments=ws_msg.attachments,
                    )
                except ConversationIdentityError as exc:
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(
                            type="error",
                            content=exc.message,
                            session_id=session.id,
                            reason=exc.code,
                            **_ws_lineage_kwargs(session.id, operator),
                            seq=_next_seq(),
                        ).model_dump_json()
                    )
                    continue
                if chat_loop == "cordis" and not await _admit_cordis_turn(ingress.message_id):
                    continue
                try:
                    if chat_loop == "cordis" and active_cordis_turn is None:
                        # Another request owns this message's turn; only that one reserves the row (#1137).
                        duplicate = await replayed_ingress_is_duplicate(
                            operator=operator, conversation_session_id=session.id, message_id=ingress.message_id,
                            metadata_json=chat_ingress_metadata(ingress))
                    else:
                        _ingress_message, duplicate = await session_manager.reserve_ingress_message(
                            session.id,
                            ws_msg.message,
                            message_id=ingress.message_id,
                            metadata_json=chat_ingress_metadata(ingress),
                            attachment_refs=ws_msg.attachments,
                        )
                except MessageIngressConflictError as exc:
                    await _cordis_blocked("chat_message_identity_conflict")
                    await log_chat_ingress_event(
                        session_id=session.id,
                        envelope=ingress,
                        status="identity_conflict",
                    )
                    active_turn_session_id = session.id
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(
                            type="error",
                            content="This message identity is already bound to another request.",
                            session_id=session.id,
                            reason="chat_message_identity_conflict",
                            **_ws_lineage_kwargs(
                                session.id,
                                operator,
                                ingress,
                                message_id=ingress.message_id,
                                degraded_state="identity_conflict",
                            ),
                            seq=_next_seq(),
                        ).model_dump_json()
                    )
                    continue
                if duplicate:
                    # A replayed message never re-runs; a row reserved before cutover blocks its new turn.
                    await _cordis_blocked("chat_message_duplicate")
                    await log_chat_ingress_event(
                        session_id=session.id,
                        envelope=ingress,
                        status="duplicate_rejected",
                    )
                    active_turn_session_id = session.id
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(
                            type="error",
                            content="This message was already accepted for this session.",
                            session_id=session.id,
                            reason="chat_message_duplicate",
                            **_ws_lineage_kwargs(
                                session.id,
                                operator,
                                ingress,
                                message_id=ingress.message_id,
                                degraded_state="duplicate_rejected",
                            ),
                            seq=_next_seq(),
                        ).model_dump_json()
                    )
                    continue
                if chat_loop == "cordis" and active_cordis_turn is None:
                    # The turn exists but its user row does not (an interrupted earlier attempt).
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(type="error", content=turn_blocked_message("agent_turn_replayed"),
                                   session_id=session.id, reason="agent_turn_replayed", seq=_next_seq()).model_dump_json()
                    )
                    continue
                await log_chat_ingress_event(
                    session_id=session.id,
                    envelope=ingress,
                    status="accepted",
                )
            elif chat_loop == "cordis" and not await _admit_cordis_turn("resume:" + uuid.uuid4().hex):
                continue
            active_turn_ingress = ingress
            active_turn_session_id = session.id
            active_turn_completed = False
            await websocket.send_text(
                WSResponse(
                    type="status",
                    content="Seraph received the message.",
                    chat_loop=str(chat_status.get("loop") or "") or None,
                    session_id=session.id,
                    **_ws_lineage_kwargs(session.id, operator, ingress),
                    seq=_next_seq(),
                ).model_dump_json()
            )
            try:
                from src.observer.manager import context_manager
                context_manager.update_last_interaction()
            except Exception:
                pass

            profile = await get_or_create_profile()
            direct_is_onboarding = not profile.onboarding_completed
            direct_runtime_path = "onboarding_agent" if direct_is_onboarding else "chat_agent"
            try:
                from src.llm_runtime import reject_removed_external_agent_route

                reject_removed_external_agent_route(runtime_path=direct_runtime_path)
            except ExternalAgentRuntimeRemovedError as exc:
                active_turn_completed = True
                await _cordis_blocked("external_agent_runtime_removed")
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        content=json.dumps(exc.payload()),
                        session_id=session.id,
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue

            if should_use_direct_local_chat(
                ws_msg.message,
                runtime_path=direct_runtime_path,
                is_onboarding=direct_is_onboarding,
            ):
                started_at = get_clock().perf_counter()
                if await _cordis_profile_changed({"direct"}):
                    active_turn_completed = True
                    continue
                # The Cordis route ran this preflight before admission.
                route_error = (None if active_cordis_turn is not None
                               else await direct_local_chat_route_error(runtime_path=direct_runtime_path))
                if route_error:
                    safe_error = await redact_secrets_in_text(route_error)
                    await log_agent_run_event(
                        session_id=session.id,
                        transport="websocket",
                        is_onboarding=direct_is_onboarding,
                        outcome="failed",
                        policy_mode=get_current_tool_policy_mode(),
                        details={
                            "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                            "message_length": len(ws_msg.message),
                            "error": safe_error,
                            "runtime": "direct-openrouter-chat",
                            "failure_stage": "route_preflight",
                        },
                    )
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(
                            type="error",
                            content=safe_error,
                            session_id=session.id,
                            seq=_next_seq(),
                        ).model_dump_json()
                    )
                    continue
                llm_request_id = f"direct-ws:{session.id}:{started_at}"
                _register_request(llm_request_id)
                auth_tokens = set_runtime_context(
                    session.id,
                    get_current_approval_mode(),
                    trust_principal=chat_principal,
                )
                direct_operator_token = set_runtime_operator(operator)
                revocation_guard_token = set_revocation_guard(revocation_guard)
                try:
                    if route_status_line := chat_runtime_status_text(await current_chat_route()):
                        await websocket.send_text(
                            WSResponse(
                                type="status",
                                content=route_status_line,
                                session_id=session.id,
                                **_ws_lineage_kwargs(session.id, operator, ingress),
                                seq=_next_seq(),
                            ).model_dump_json()
                        )
                    streamed_parts: list[str] = []
                    emitted_safe_chars = 0
                    attested_events: list[AttestedStreamEvent] = []
                    attested_latest: AttestedStreamEvent | None = None
                    attested_terminal: AttestedStreamEvent | None = None

                    def _on_attested_event(event: AttestedStreamEvent) -> None:
                        nonlocal attested_latest, attested_terminal
                        attested_events.append(event)
                        if (
                            attested_terminal is not None
                            and attested_terminal.verification_state is StreamVerificationState.RECEIPT_FAILED
                        ):
                            return
                        attested_latest = event
                        if event.is_terminal:
                            if attested_terminal is not None:
                                attested_terminal = AttestedStreamEvent(
                                    verification_state=StreamVerificationState.RECEIPT_FAILED,
                                    is_terminal=True,
                                    retract_stream=True,
                                    reason_code="near_attestation_stream_duplicate_terminal",
                                    tcb_status=event.tcb_status,
                                    amber_disclosure=event.amber_disclosure,
                                    completion_id=event.completion_id,
                                )
                                attested_latest = attested_terminal
                            else:
                                attested_terminal = event

                    async def _send_attested_retraction(reason_code: str, failed_event: AttestedStreamEvent | None = None) -> None:
                        if failed_event is not None and failed_event.verification_state is StreamVerificationState.RECEIPT_FAILED:
                            frame = _dump_ws_response(
                                WSResponse(
                                    type="error",
                                    content="NEAR receipt verification failed; streamed output was retracted.",
                                    session_id=session.id,
                                    reason=reason_code,
                                    seq=_next_seq(),
                                ),
                                attestation_event=failed_event,
                            )
                        else:
                            frame = json.dumps({
                                **WSResponse(
                                    type="error",
                                    content="NEAR receipt verification failed; streamed output was retracted.",
                                    session_id=session.id,
                                    reason=reason_code,
                                    seq=_next_seq(),
                                ).model_dump(),
                                "verification_state": StreamVerificationState.RECEIPT_FAILED.value,
                                "retract_stream": True,
                                "reason_code": reason_code,
                            })
                        await websocket.send_text(frame)

                    async def _stream_direct_reply() -> str:
                        nonlocal emitted_safe_chars
                        # aclosing: a cancelled or disconnected turn closes the
                        # provider stream in this task, so a NEAR TEE stream
                        # still reads its billing back inside the lease.
                        attested_token = set_attested_stream_event_callback(_on_attested_event)
                        try:
                            with _ws_inference_ctx(operator):
                                async with aclosing(stream_direct_local_chat(
                                    ws_msg.message,
                                    runtime_path=direct_runtime_path,
                                    is_onboarding=direct_is_onboarding,
                                    session_id=session.id,
                                    **({"ui_context": ws_msg.ui_context} if ws_msg.ui_context is not None else {}),
                                )) as direct_stream:
                                    async for delta in direct_stream:
                                        if attested_terminal is not None:
                                            continue
                                        streamed_parts.append(delta)
                                        safe_delta, emitted_safe_chars = await redact_secrets_for_streaming_snapshot(
                                            "".join(streamed_parts),
                                            emitted_safe_chars,
                                        )
                                        if safe_delta:
                                            await websocket.send_text(
                                                _dump_ws_response(
                                                    WSResponse(
                                                        type="delta",
                                                        content=safe_delta,
                                                        session_id=session.id,
                                                        **_ws_lineage_kwargs(session.id, operator, ingress),
                                                        seq=_next_seq(),
                                                    ),
                                                    attestation_event=attested_latest,
                                                )
                                            )
                        finally:
                            reset_attested_stream_event_callback(attested_token)
                        if attested_events and (
                            attested_terminal is None
                            or attested_terminal.verification_state is not StreamVerificationState.RECEIPT_VERIFIED
                        ):
                            reason_code = (
                                attested_terminal.reason_code
                                if attested_terminal is not None and attested_terminal.reason_code
                                else "near_tee_receipt_verification_failed"
                            )
                            raise _AttestedStreamReceiptFailed(reason_code, attested_terminal)
                        return "".join(streamed_parts).strip()

                    try:
                        final_result = await _authorized_with_timeout(
                            _stream_direct_reply(),
                            auth_revoked,
                            timeout=direct_chat_turn_timeout(),
                        )
                    except WebSocketDisconnect:
                        raise
                    except asyncio.TimeoutError:
                        raise
                    except _OperatorSessionRevoked:
                        raise
                    except _AttestedStreamReceiptFailed:
                        raise
                    except NoCompliantModelRouteError as exc:
                        # Route admission failed before an upstream request
                        # could be sent. Do not describe this as an uncertain
                        # remote outcome or ask the operator to retry a call
                        # that never reached OpenRouter.
                        raise exc
                    except Exception as exc:
                        if attested_events:
                            reason_code = (
                                attested_terminal.reason_code
                                if attested_terminal is not None and attested_terminal.reason_code
                                else getattr(exc, "code", None) or "near_tee_receipt_verification_failed"
                            )
                            raise _AttestedStreamReceiptFailed(reason_code, attested_terminal) from exc
                        raise _DirectStreamOutcomeUncertain(str(exc)) from exc

                    final_result = await redact_secrets_in_text(final_result, fail_closed=True)
                except WebSocketDisconnect:
                    active_turn_completed = True
                    await _cordis_blocked("websocket_disconnected")
                    raise
                except _AttestedStreamReceiptFailed as exc:
                    await _cordis_blocked(exc.reason_code)
                    await log_agent_run_event(
                        session_id=session.id,
                        transport="websocket",
                        is_onboarding=direct_is_onboarding,
                        outcome="failed",
                        policy_mode=get_current_tool_policy_mode(),
                        details={
                            "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                            "message_length": len(ws_msg.message),
                            "error": exc.reason_code,
                            "request_id": llm_request_id,
                            "runtime": "direct-openrouter-chat",
                            "verification_state": StreamVerificationState.RECEIPT_FAILED.value,
                            "retract_stream": True,
                        },
                    )
                    active_turn_completed = True
                    await _send_attested_retraction(exc.reason_code, exc.terminal)
                    continue
                except _OperatorSessionRevoked:
                    active_turn_completed = True
                    await _cordis_blocked("native_original_root_inactive")
                    if attested_events:
                        with suppress(WebSocketDisconnect):
                            await _send_attested_retraction("native_original_root_inactive", attested_terminal)
                    raise
                except asyncio.TimeoutError:
                    await _cordis_blocked("agent_turn_timed_out")
                    _mark_request_timed_out(llm_request_id)
                    timeout_details = {
                        "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                        "message_length": len(ws_msg.message),
                        "timeout_seconds": direct_chat_turn_timeout(),
                        "request_id": llm_request_id,
                        "runtime": "direct-openrouter-chat",
                    }
                    if attested_events:
                        timeout_details["verification_state"] = StreamVerificationState.RECEIPT_FAILED.value
                        timeout_details["retract_stream"] = True
                    await log_agent_run_event(
                        session_id=session.id,
                        transport="websocket",
                        is_onboarding=direct_is_onboarding,
                        outcome="timed_out",
                        policy_mode=get_current_tool_policy_mode(),
                        details=timeout_details,
                    )
                    active_turn_completed = True
                    if attested_events:
                        await _send_attested_retraction("agent_turn_timed_out", attested_terminal)
                    else:
                        await websocket.send_text(
                            WSResponse(
                                type="error",
                                content=chat_timeout_message(await current_chat_route()),
                                session_id=session.id,
                                seq=_next_seq(),
                            ).model_dump_json()
                        )
                    continue
                except NoCompliantModelRouteError as exc:
                    await _cordis_blocked(NoCompliantModelRouteError.code)
                    safe_error = await redact_secrets_in_text(str(exc) or NoCompliantModelRouteError.code)
                    blocked_fields = await route_block_frame_fields(exc)
                    logger.info("Direct OpenRouter websocket chat blocked before provider contact", extra={"reason": safe_error})
                    await log_agent_run_event(
                        session_id=session.id,
                        transport="websocket",
                        is_onboarding=direct_is_onboarding,
                        outcome="blocked",
                        policy_mode=get_current_tool_policy_mode(),
                        details={
                            "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                            "message_length": len(ws_msg.message),
                            "error": safe_error,
                            "request_id": llm_request_id,
                            "runtime": "direct-openrouter-chat",
                            "failure_stage": "route_preflight",
                            "remote_outcome": "not_contacted",
                            "retry_required": False,
                        },
                    )
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(
                            type="error",
                            **blocked_fields,
                            reason=NoCompliantModelRouteError.code,
                            session_id=session.id,
                            seq=_next_seq(),
                        ).model_dump_json()
                    )
                    continue
                except _DirectStreamOutcomeUncertain as exc:
                    await _cordis_blocked("provider_outcome_uncertain")
                    logger.warning(
                        "Direct OpenRouter websocket stream ended with an uncertain outcome; automatic retry suppressed",
                        exc_info=True,
                    )
                    safe_error = await redact_secrets_in_text(str(exc) or "provider stream failed")
                    uncertain_message = chat_stream_uncertain_message(await current_chat_route())
                    await log_agent_run_event(
                        session_id=session.id,
                        transport="websocket",
                        is_onboarding=direct_is_onboarding,
                        outcome="uncertain",
                        policy_mode=get_current_tool_policy_mode(),
                        details={
                            "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                            "message_length": len(ws_msg.message),
                            "error": safe_error,
                            "request_id": llm_request_id,
                            "runtime": "direct-openrouter-chat",
                            "failure_stage": "streaming",
                            "remote_outcome": "uncertain",
                            "retry_required": True,
                        },
                    )
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(
                            type="error",
                            content=uncertain_message,
                            session_id=session.id,
                            seq=_next_seq(),
                        ).model_dump_json()
                    )
                    continue
                except Exception as e:
                    await _cordis_blocked("agent_turn_failed")
                    logger.exception("Direct OpenRouter websocket chat failed")
                    own_fields = own_server_failure_fields(e)
                    safe_error = await redact_secrets_in_text(
                        own_fields["content"] if own_fields else f"Agent error: {e}")
                    await log_agent_run_event(
                        session_id=session.id,
                        transport="websocket",
                        is_onboarding=direct_is_onboarding,
                        outcome="failed",
                        policy_mode=get_current_tool_policy_mode(),
                        details={
                            "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                            "message_length": len(ws_msg.message),
                            "error": safe_error,
                            "request_id": llm_request_id,
                            "runtime": "direct-openrouter-chat",
                        },
                    )
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(
                            type="error",
                            **({**own_fields, "content": safe_error} if own_fields else {"content": safe_error}),
                            session_id=session.id,
                            seq=_next_seq(),
                        ).model_dump_json()
                    )
                    continue
                finally:
                    if revocation_guard_token is not None:
                        reset_revocation_guard(revocation_guard_token)
                        revocation_guard_token = None
                    reset_runtime_operator(direct_operator_token)
                    reset_runtime_context(auth_tokens)
                    _finish_request(llm_request_id)

                direct_assistant_message_id = (
                    assistant_message_id_for_ingress(ingress) if ingress is not None else None
                )
                direct_attestation_extra = (
                    attested_terminal.to_wire_fields()
                    if attested_terminal is not None
                    else None
                )
                direct_metadata = (
                    chat_assistant_metadata(
                        ingress,
                        message_id=direct_assistant_message_id,
                        extra=direct_attestation_extra,
                    )
                    if ingress is not None and direct_assistant_message_id is not None
                    else None
                )
                if active_cordis_turn is not None:
                    settle_reason = await _settle_cordis_reply(
                        active_cordis_turn, session.id, final_result, direct_assistant_message_id, direct_metadata,
                        direct=True)
                    if settle_reason is not None:
                        active_turn_completed = True
                        await websocket.send_text(
                            WSResponse(
                                type="error",
                                content=turn_blocked_message(settle_reason),
                                session_id=session.id,
                                reason=settle_reason,
                                seq=_next_seq(),
                            ).model_dump_json()
                        )
                        continue
                else:
                    await session_manager.add_message(
                        session.id,
                        "assistant",
                        final_result,
                        metadata_json=direct_metadata,
                        message_id=direct_assistant_message_id,
                    )
                active_turn_completed = True
                await log_agent_run_event(
                    session_id=session.id,
                    transport="websocket",
                    is_onboarding=direct_is_onboarding,
                    outcome="succeeded",
                    policy_mode=get_current_tool_policy_mode(),
                    details={
                        "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                        "message_length": len(ws_msg.message),
                        "response_length": len(final_result),
                        "request_id": llm_request_id,
                        "runtime": "direct-openrouter-chat",
                    },
                )
                await websocket.send_text(
                    _dump_ws_response(
                        WSResponse(
                            type="final",
                            content=final_result,
                            session_id=session.id,
                            **_ws_lineage_kwargs(
                                session.id,
                                operator,
                                ingress,
                                message_id=(
                                    assistant_message_id_for_ingress(ingress)
                                    if ingress is not None
                                    else None
                                ),
                            ),
                            seq=_next_seq(),
                        ),
                        attestation_event=attested_terminal,
                    )
                )
                continue

            await websocket.send_text(
                WSResponse(
                    type="status",
                    content="Seraph is preparing the agent context.",
                    session_id=session.id,
                    **_ws_lineage_kwargs(session.id, operator, ingress),
                    seq=_next_seq(),
                ).model_dump_json()
            )
            build_op_token = set_runtime_operator(operator)
            try:
                agent, is_onboarding, specialist_names = await _build_agent(
                    session.id,
                    ws_msg.message,
                    owner_principal_id=operator.principal.principal_id,
                    owner_session_id=operator.session_id,
                    trust_principal=chat_principal,
                )
            finally:
                reset_runtime_operator(build_op_token)
            if not is_onboarding:
                append_ui_context_instructions(agent, ws_msg.ui_context)
            if active_cordis_turn is not None:
                if await _cordis_profile_changed({"onboarding" if is_onboarding else "agent"}):
                    active_turn_completed = True
                    continue
                # #1108: the turn's step executor runs the loop; agent.run is never called on this route.
                runner = active_cordis_turn.bind(agent)
            else:
                runner = agent
            if route_status_line := chat_runtime_status_text(await current_chat_route()):
                await websocket.send_text(
                    WSResponse(
                        type="status",
                        content=route_status_line,
                        session_id=session.id,
                        **_ws_lineage_kwargs(session.id, operator, ingress),
                        seq=_next_seq(),
                    ).model_dump_json()
                )

            step_num = 0
            final_result = ""
            tool_call_count = 0
            started_at = get_clock().perf_counter()
            run_outcome = "succeeded"

            try:
                queue: asyncio.Queue = asyncio.Queue()
                loop = asyncio.get_running_loop()
                llm_request_id = f"agent-ws:{session.id}:{started_at}"
                _register_request(llm_request_id)
                tokens = set_runtime_context(
                    session.id,
                    context_manager.get_context(
                        owner_principal_id=operator.principal.principal_id,
                        owner_session_id=operator.session_id,
                    ).approval_mode,
                    trust_principal=chat_principal,
                )
                revocation_guard_token = set_revocation_guard(revocation_guard)
                llm_request_token = set_current_llm_request_id(llm_request_id)
                operator_token = set_runtime_operator(operator)
                stream_closed = Event()

                def _emit_stream_delta(chunk: str) -> None:
                    if chunk and not auth_revoked.is_set() and not stream_closed.is_set():
                        with suppress(RuntimeError):
                            loop.call_soon_threadsafe(queue.put_nowait, (_DELTA, chunk))

                stream_delta_token = set_own_server_stream_delta_callback(_emit_stream_delta)
                with _ws_inference_ctx(operator):
                    run_ctx = contextvars.copy_context()
                reset_own_server_stream_delta_callback(stream_delta_token)
                reset_runtime_operator(operator_token)
                reset_runtime_context(tokens)
                reset_current_llm_request_id(llm_request_token)
                loop.run_in_executor(None, run_ctx.run, _run_agent_to_queue, runner, ws_msg.message, queue, loop)

                async def _drain_queue():
                    nonlocal step_num, final_result, tool_call_count
                    agent_streamed_parts: list[str] = []
                    agent_emitted_chars = 0
                    while True:
                        step = await queue.get()
                        if step is _DONE:
                            break
                        if isinstance(step, Exception):
                            raise step

                        if isinstance(step, tuple) and len(step) == 2 and step[0] is _DELTA:
                            agent_streamed_parts.append(str(step[1]))
                            snapshot = "".join(agent_streamed_parts)
                            if active_cordis_turn is not None:
                                snapshot = active_cordis_turn.sensitive.scrub(snapshot)
                            safe_delta, agent_emitted_chars = await redact_secrets_for_streaming_snapshot(
                                snapshot,
                                agent_emitted_chars,
                            )
                            if safe_delta:
                                await websocket.send_text(
                                    WSResponse(
                                        type="delta",
                                        content=safe_delta,
                                        session_id=session.id,
                                        **_ws_lineage_kwargs(session.id, operator, ingress),
                                        seq=_next_seq(),
                                    ).model_dump_json()
                                )
                            continue

                        if isinstance(step, ToolCall):
                            if step.name == "final_answer":
                                continue
                            agent_streamed_parts.clear()
                            agent_emitted_chars = 0
                            tool_call_count += 1
                            step_num += 1
                            content = _format_tool_step(step.name, step.arguments, specialist_names)
                            await websocket.send_text(
                                WSResponse(
                                    type="step",
                                    content=content,
                                    session_id=session.id,
                                    **_ws_lineage_kwargs(session.id, operator, ingress),
                                    step=step_num,
                                    seq=_next_seq(),
                                ).model_dump_json()
                            )

                        elif isinstance(step, ActionStep):
                            if step.observations and not step.is_final_answer:
                                agent_streamed_parts.clear()
                                agent_emitted_chars = 0
                                safe_observations = await redact_secrets_in_text(step.observations)
                                step_num += 1
                                await websocket.send_text(
                                    WSResponse(
                                        type="step",
                                        content=safe_observations,
                                        session_id=session.id,
                                        **_ws_lineage_kwargs(session.id, operator, ingress),
                                        step=step_num,
                                        seq=_next_seq(),
                                    ).model_dump_json()
                                )

                        elif isinstance(step, FinalAnswerStep):
                            raw_final = str(step.output)
                            if active_cordis_turn is not None:
                                raw_final = active_cordis_turn.sensitive.scrub(raw_final)
                            final_result = await redact_secrets_in_text(raw_final, fail_closed=True)

                drain_task = asyncio.create_task(
                    _drain_queue(),
                    name=f"ws-drain:{session.id[:8]}",
                )
                try:
                    await _authorized_with_timeout(
                        drain_task,
                        auth_revoked,
                        timeout=settings.agent_chat_timeout,
                    )
                except Exception:
                    if not drain_task.done():
                        drain_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await drain_task
                    raise
                finally:
                    stream_closed.set()

            except _OperatorSessionRevoked:
                active_turn_completed = True
                await _cordis_blocked("native_original_root_inactive")
                raise
            except RuntimeRevokedError as exc:
                # #1116: a tool saw the revocation and the agent loop left at
                # once. This is the revoked outcome, never a generic agent
                # error and never a success: block the turn, close the socket
                # as the session watcher does, and leave the handler.
                active_turn_completed = True
                auth_revoked.set()
                revocation_guard.set()
                await _cordis_blocked("native_original_root_inactive")
                with suppress(Exception):
                    await websocket.close(code=4401, reason="session_revoked")
                raise _OperatorSessionRevoked from exc
            except NoCompliantModelRouteError as exc:
                await _cordis_blocked(NoCompliantModelRouteError.code)
                safe_reason = await redact_secrets_in_text(str(exc) or NoCompliantModelRouteError.code)
                # Earlier steps of this turn may already have called the
                # provider; then the denial is a mid-turn block, not preflight.
                contacted = request_provider_contacted(llm_request_id)
                logger.info(
                    "WebSocket OpenRouter agent chat blocked mid-turn after provider contact"
                    if contacted else "WebSocket OpenRouter agent chat blocked before provider contact",
                    extra={"reason": safe_reason},
                )
                await log_agent_run_event(
                    session_id=session.id,
                    transport="websocket",
                    is_onboarding=is_onboarding,
                    outcome="blocked",
                    policy_mode=get_current_tool_policy_mode(),
                    details={
                        "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                        "message_length": len(ws_msg.message),
                        "error": safe_reason,
                        "request_id": llm_request_id,
                        "runtime": "openrouter-agent",
                        "step_count": step_num,
                        "failure_stage": "mid_turn_route" if contacted else "route_preflight",
                        "remote_outcome": "contacted_before_block" if contacted else "not_contacted",
                        "retry_required": False,
                    },
                )
                active_turn_completed = True
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        **await route_block_frame_fields(exc, provider_contacted=contacted),
                        reason=NoCompliantModelRouteError.code,
                        session_id=session.id,
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue
            except asyncio.TimeoutError:
                logger.warning("Agent timed out after %ds for session %s", settings.agent_chat_timeout, session.id)
                run_outcome = "timed_out"
                if active_cordis_turn is not None:
                    # Stop the worker at its next boundary; the timeout reply still settles once.
                    active_cordis_turn.cancel()
                _mark_request_timed_out(llm_request_id)
                await log_agent_run_event(
                    session_id=session.id,
                    transport="websocket",
                    is_onboarding=is_onboarding,
                    outcome="timed_out",
                    policy_mode=get_current_tool_policy_mode(),
                    details={
                        "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                        "message_length": len(ws_msg.message),
                        "step_count": step_num,
                        "tool_call_count": tool_call_count,
                        "timeout_seconds": settings.agent_chat_timeout,
                        "request_id": llm_request_id,
                    },
                )
                # The reply names where the model runs (#1280) and keeps the old
                # suggestion to narrow the request.
                final_result = (f"{chat_timeout_message(await current_chat_route())} "
                                "You can also rephrase or narrow your request.")

            except ApprovalRequired as exc:
                resume_message = (
                    active_cordis_turn.build_approval_resume_message(ws_msg.message, paused_tool=exc.tool_name)
                    if active_cordis_turn is not None else ws_msg.message
                )
                await _cordis_blocked("approval_required")
                await approval_repository.merge_details(
                    exc.approval_id,
                    # #1096 / #1561: scrub sealed values and list any already-completed tool calls.
                    {"resume_message": resume_message},
                )
                try:
                    approval_row = await approval_repository.get(exc.approval_id)
                except Exception:
                    approval_row = None
                approval_metadata = _approval_transport_metadata(exc, approval_row)
                await audit_repository.log_event(
                    session_id=exc.session_id,
                    actor="agent",
                    event_type="approval_requested",
                    tool_name=exc.tool_name,
                    risk_level=exc.risk_level,
                    policy_mode=get_current_tool_policy_mode(),
                    summary=exc.summary,
                )
                active_turn_completed = True
                await websocket.send_text(
                    WSResponse(
                        type="approval_required",
                        content=(
                            f"{exc.summary}\n\n"
                            "This is a high-risk action. Approve it in chat to continue automatically."
                        ),
                        session_id=session.id,
                        **_ws_lineage_kwargs(
                            session.id,
                            operator,
                            ingress,
                            degraded_state="approval_required",
                        ),
                        seq=_next_seq(),
                        approval_id=exc.approval_id,
                        tool_name=exc.tool_name,
                        risk_level=exc.risk_level,
                        **approval_metadata,
                    ).model_dump_json()
                )
                continue
            except ClarificationRequired as exc:
                rendered = await redact_secrets_in_text(exc.render_message())
                clarification_message_id = (
                    assistant_message_id_for_ingress(ingress, suffix="clarification")
                    if ingress is not None
                    else None
                )
                await (_settle_cordis_clarification(active_cordis_turn) if active_cordis_turn is not None
                       else session_manager.add_message)(
                    session.id,
                    "assistant",
                    rendered,
                    metadata_json=(
                        chat_assistant_metadata(
                            ingress,
                            message_id=clarification_message_id,
                            display_role="clarification",
                            extra={
                                "question": exc.question,
                                "reason": exc.reason,
                                "options": exc.options,
                            },
                        )
                        if ingress is not None and clarification_message_id is not None
                        else json.dumps({
                            "display_role": "clarification",
                            "question": exc.question,
                            "reason": exc.reason,
                            "options": exc.options,
                        })
                    ),
                    message_id=clarification_message_id,
                )
                active_turn_completed = True
                await audit_repository.log_event(
                    session_id=session.id,
                    actor="agent",
                    event_type="clarification_requested",
                    tool_name="clarify",
                    risk_level="low",
                    policy_mode=get_current_tool_policy_mode(),
                    summary=exc.question,
                    details={
                        "reason": exc.reason,
                        "options": exc.options,
                    },
                )
                await websocket.send_text(
                    WSResponse(
                        type="clarification_required",
                        content=rendered,
                        session_id=session.id,
                        **_ws_lineage_kwargs(
                            session.id,
                            operator,
                            ingress,
                            message_id=clarification_message_id,
                        ),
                        seq=_next_seq(),
                        question=exc.question,
                        reason=exc.reason or None,
                        options=exc.options or None,
                    ).model_dump_json()
                )
                continue

            except Exception as e:
                turn_reason = turn_failure_reason(e) if active_cordis_turn is not None else None
                await _cordis_blocked(turn_reason or "agent_turn_failed")
                logger.exception("Agent streaming failed")
                own_fields = None if turn_reason else own_server_failure_fields(e)
                safe_error = await redact_secrets_in_text(
                    turn_blocked_message(turn_reason, active_cordis_turn) if turn_reason
                    else own_fields["content"] if own_fields else f"Agent error: {e}")
                await log_agent_run_event(
                    session_id=session.id,
                    transport="websocket",
                    is_onboarding=is_onboarding,
                    outcome="failed",
                    policy_mode=get_current_tool_policy_mode(),
                    details={
                        "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                        "message_length": len(ws_msg.message),
                        "step_count": step_num,
                        "tool_call_count": tool_call_count,
                        "error": safe_error,
                        "request_id": llm_request_id,
                    },
                )
                active_turn_completed = True
                await websocket.send_text(
                    WSResponse(
                        type="error",
                        **({**own_fields, "content": safe_error} if own_fields else {"content": safe_error}),
                        session_id=session.id,
                        seq=_next_seq(),
                    ).model_dump_json()
                )
                continue
            finally:
                if revocation_guard_token is not None:
                    reset_revocation_guard(revocation_guard_token)
                    revocation_guard_token = None
                if "llm_request_id" in locals():
                    _finish_request(llm_request_id)

            generic_assistant_message_id = (
                assistant_message_id_for_ingress(ingress) if ingress is not None else None
            )
            generic_metadata = (
                chat_assistant_metadata(
                    ingress,
                    message_id=generic_assistant_message_id,
                )
                if ingress is not None and generic_assistant_message_id is not None
                else None
            )
            if active_cordis_turn is not None:
                settle_reason = await _settle_cordis_reply(
                    active_cordis_turn, session.id, final_result, generic_assistant_message_id, generic_metadata,
                    timed_out=run_outcome == "timed_out")
                if settle_reason is not None:
                    active_turn_completed = True
                    await websocket.send_text(
                        WSResponse(
                            type="error",
                            content=turn_blocked_message(settle_reason),
                            session_id=session.id,
                            reason=settle_reason,
                            seq=_next_seq(),
                        ).model_dump_json()
                    )
                    continue
            else:
                await session_manager.add_message(
                    session.id,
                    "assistant",
                    final_result,
                    metadata_json=generic_metadata,
                    message_id=generic_assistant_message_id,
                )
            active_turn_completed = True
            if run_outcome == "succeeded":
                await log_agent_run_event(
                    session_id=session.id,
                    transport="websocket",
                    is_onboarding=is_onboarding,
                    outcome="succeeded",
                    policy_mode=get_current_tool_policy_mode(),
                    details={
                        "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
                        "message_length": len(ws_msg.message),
                        "response_length": len(final_result),
                        "step_count": step_num,
                        "tool_call_count": tool_call_count,
                        "request_id": llm_request_id,
                    },
                )
            await websocket.send_text(
                WSResponse(
                    type="final",
                    content=final_result,
                    session_id=session.id,
                    **_ws_lineage_kwargs(
                        session.id,
                        operator,
                        ingress,
                        message_id=generic_assistant_message_id,
                        degraded_state=("agent_timed_out" if run_outcome == "timed_out" else None),
                    ),
                    seq=_next_seq(),
                ).model_dump_json()
            )

            # After a few onboarding exchanges, mark complete
            if is_onboarding:
                msg_count = await session_manager.count_messages(session.id)
                if msg_count >= 6:  # ~3 user messages + 3 agent responses
                    await mark_onboarding_complete()
                    logger.info("Onboarding completed")

            # Trigger memory consolidation in background (only for assistant responses)
            if final_result:
                try:
                    from src.memory.flush import flush_session_memory
                    from src.utils.background import track_task
                    track_task(
                        flush_session_memory(session.id, trigger="post_response", root_principal=chat_principal),
                        name=f"consolidate-{session.id[:8]}",
                    )
                except Exception:
                    logger.debug("Failed to schedule memory consolidation", exc_info=True)

    except _OperatorSessionRevoked:
        ws_manager.disconnect(websocket)
        logger.info("WebSocket closed because the operator session was revoked or expired")
    except WebSocketDisconnect:
        if not auth_revoked.is_set():
            await _record_interrupted_turn()
        ws_manager.disconnect(websocket)
        logger.info("WebSocket client disconnected")
    except asyncio.CancelledError:
        # A Cordis turn never outlives its socket handler: cancel it and write the
        # one fenced interrupted row (legacy keeps its prior behaviour).
        if active_cordis_turn is not None and not auth_revoked.is_set():
            with suppress(Exception):
                await asyncio.shield(_record_interrupted_turn())
        ws_manager.disconnect(websocket)
        raise
    except RuntimeError as exc:
        ws_manager.disconnect(websocket)
        if "WebSocket is not connected" in str(exc):
            await _record_interrupted_turn()
            logger.info("WebSocket client disconnected before next receive")
            return
        raise
    finally:
        if active_cordis_turn is not None:
            # #1096: the socket's last turn is over: forget its live secret values.
            active_cordis_turn.sensitive.clear()
        if legacy_turn_held:
            legacy_turns.leave(AGENT_LOOP_DOMAIN)
        if flush_task is not None and not flush_task.done():
            flush_task.cancel()
            with suppress(asyncio.CancelledError):
                await flush_task
        if not revocation_task.done():
            revocation_task.cancel()
            with suppress(asyncio.CancelledError):
                await revocation_task

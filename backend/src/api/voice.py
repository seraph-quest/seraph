"""Voice API endpoints (/api/voice/*) and streaming bidirectional WebSocket (/ws/voice)."""
from __future__ import annotations

import asyncio
import base64
import contextvars
import json
import logging
import math
import uuid
from collections.abc import Callable
from contextlib import aclosing, contextmanager, suppress
from threading import Event, Lock
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from smolagents import ActionStep, FinalAnswerStep, ToolCall  # type: ignore[import-untyped]

from config.settings import settings
from src.agent.direct_chat import (
    direct_chat_turn_timeout,
    own_server_failure_fields,
    should_use_direct_local_chat,
    stream_direct_local_chat,
)
from src.agent.exceptions import ClarificationRequired
from src.agent.session import (
    MessageIngressConflictError,
    SessionNotFoundError,
    SessionOwnerMismatchError,
    session_manager,
)
from src.api.chat import (
    ChatAuthorityError,
    ChatIngressValidationError,
    _approval_transport_metadata,
    _bind_chat_principal,
    assistant_message_id_for_ingress,
    build_chat_ingress_envelope,
    chat_assistant_metadata,
    chat_ingress_metadata,
    log_chat_ingress_event,
    validate_chat_message,
)
from src.api.profile import get_or_create_profile
from src.approval.exceptions import ApprovalRequired
from src.approval.repository import approval_repository
from src.approval.runtime import (
    get_current_approval_mode,
    reset_runtime_context,
    reset_runtime_operator,
    set_runtime_context,
    set_runtime_operator,
)
from src.audit.formatting import format_tool_call_summary
from src.audit.repository import audit_repository
from src.auth.cancellation import RuntimeRevokedError, reset_revocation_guard, set_revocation_guard
from src.auth.coach_phone import CoachPhoneOperator, coach_phone_inference, require_current_coach_phone_owner
from src.auth.middleware import authenticate_websocket, is_auth_storage_busy
from src.auth.service import (
    AuthFailure,
    auth_enabled,
    authenticate_websocket_session,
    bind_operator_principal,
    local_no_login_active,
)
from src.conversation.identity import ConversationIdentityError
from src.db.engine import get_session
from src.llm_runtime import _finish_request, _register_request, reset_current_llm_request_id, set_current_llm_request_id
from src.model_fabric.near_attestation_policy import (
    NearAttestationDenied,
    StreamVerificationState,
)
from src.model_fabric.near_tee import (
    AttestedStreamEvent,
    reset_attested_stream_event_callback,
    set_attested_stream_event_callback,
)
from src.model_fabric.own_server_stream_tools import (
    reset_own_server_stream_cancel_event,
    reset_own_server_stream_delta_callback,
    set_own_server_stream_cancel_event,
    set_own_server_stream_delta_callback,
)
from src.observer.manager import context_manager
from src.runtime_plugins.agent_turns import (
    AGENT_LOOP_DOMAIN,
    CordisTurn,
    TurnBlocked,
    enter_chat_route,
    replayed_ingress_is_duplicate,
    turn_blocked_message,
    turn_failure_reason,
)
from src.runtime_plugins.cutover import legacy_turns
from src.scheduler.connection_manager import ws_manager
from src.tools.policy import get_current_tool_policy_mode
from src.utils.background import track_task
from src.utils.clock import get_clock
from src.vault.redaction import redact_secrets_for_streaming_snapshot, redact_secrets_in_text
from src.voice.client import MAX_STT_AUDIO_BYTES, MAX_TTS_TEXT_CHARS, VoiceServiceError, voice_service_client
from src.voice.sentence_chunker import extract_speakable_sentences
from src.vlm_runtime import direct_local_chat_route_error

logger = logging.getLogger(__name__)

router = APIRouter()
ws_router = APIRouter()

_VOICE_DELTA = object()
_MAX_WS_RAW_AUDIO_BYTES = 10 * 1024 * 1024
_MAX_WS_B64_AUDIO_LEN = ((_MAX_WS_RAW_AUDIO_BYTES + 2) // 3) * 4 + 64
_MAX_CLIENT_MSG_ID_LEN = 128


def _normalize_client_msg_id(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > _MAX_CLIENT_MSG_ID_LEN:
        raise ChatIngressValidationError(
            f"client_msg_id must not exceed {_MAX_CLIENT_MSG_ID_LEN} characters.",
            code="voice_frame_invalid",
        )
    return cleaned


async def _scrub_voice_text(
    text: str,
    active_cordis_turn: CordisTurn | None,
    *,
    max_len: int | None = None,
) -> str:
    cleaned = str(text or "")
    if active_cordis_turn is not None:
        cleaned = active_cordis_turn.sensitive.scrub_text(cleaned)
    safe = await redact_secrets_in_text(cleaned, fail_closed=True)
    if max_len is not None and len(safe) > max_len:
        return safe[:max_len] + "..."
    return safe


class _VoiceProactiveAdapter:
    """Forwards ConnectionManager proactive broadcasts onto /ws/voice as scrubbed voice.proactive frames."""

    def __init__(
        self,
        *,
        websocket: WebSocket,
        send_lock: asyncio.Lock,
        auth_revoked: asyncio.Event,
        active_cordis_turn_ref: list[CordisTurn | None],
    ) -> None:
        self._websocket = websocket
        self._send_lock = send_lock
        self._auth_revoked = auth_revoked
        self._active_cordis_turn_ref = active_cordis_turn_ref

    async def send_text(self, raw_payload: str) -> None:
        if self._auth_revoked.is_set():
            raise RuntimeError("voice_socket_revoked")
        try:
            data = json.loads(raw_payload)
        except ValueError:
            return
        if not isinstance(data, dict) or data.get("type") != "proactive":
            return
        safe_content = await _scrub_voice_text(
            str(data.get("content") or ""),
            self._active_cordis_turn_ref[0],
            max_len=2000,
        )
        if self._auth_revoked.is_set():
            raise RuntimeError("voice_socket_revoked")
        frame = {
            "type": "voice.proactive",
            "content": safe_content,
            "session_id": data.get("session_id") or data.get("conversation_id") or None,
            "category": str(data.get("intervention_type") or data.get("category") or "proactive"),
        }
        async with self._send_lock:
            if self._auth_revoked.is_set():
                raise RuntimeError("voice_socket_revoked")
            await self._websocket.send_text(json.dumps(frame))


class VoiceTtsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(..., min_length=1, max_length=MAX_TTS_TEXT_CHARS)
    voice: str | None = Field(default=None, max_length=40)
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    language: str | None = Field(default=None, max_length=16)


def _normalize_voice_language(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()[:16]
    if not cleaned or cleaned.lower() == "auto":
        return None
    return cleaned


def _require_operator_owner(request: Request) -> tuple[Any, str]:
    operator = getattr(request.state, "operator", None)
    owner_principal_id = getattr(getattr(operator, "principal", None), "principal_id", None)
    if not operator or not owner_principal_id:
        raise HTTPException(status_code=401, detail={"code": "authentication_required"})
    return operator, str(owner_principal_id)


async def _read_bounded_upload(upload: UploadFile, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=400, detail={"code": "voice_audio_too_large", "message": "Audio exceeds 15 MB limit."})
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        raise HTTPException(status_code=400, detail={"code": "voice_audio_empty", "message": "Audio file is empty."})
    return raw


@router.get("/voice/status")
async def get_voice_status(request: Request, response: Response) -> dict[str, object]:
    from src.voice.catalog import build_voice_metadata

    _require_operator_owner(request)
    response.headers["Cache-Control"] = "no-store"
    status = await voice_service_client.status()
    raw_voices = status.get("voices")
    voices_list = raw_voices if isinstance(raw_voices, list) else []
    return {
        **status,
        "voice_metadata": build_voice_metadata(voices_list),
    }


@router.post("/voice/stt")
async def post_voice_stt(
    request: Request,
    response: Response,
    audio: UploadFile = File(...),
    language: str | None = Form(default=None),
) -> dict[str, object]:
    _require_operator_owner(request)
    response.headers["Cache-Control"] = "no-store"
    raw = await _read_bounded_upload(audio, MAX_STT_AUDIO_BYTES)
    try:
        return await voice_service_client.transcribe(
            raw,
            filename=audio.filename or "clip.webm",
            content_type=audio.content_type or "audio/webm",
            language=language,
        )
    except VoiceServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc


@router.post("/voice/tts")
async def post_voice_tts(request: Request, body: VoiceTtsRequest) -> Response:
    _require_operator_owner(request)
    try:
        wav_bytes = await voice_service_client.synthesize(
            body.text,
            voice=body.voice,
            speed=body.speed,
            language=_normalize_voice_language(body.language),
        )
    except VoiceServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc
    return Response(
        content=wav_bytes,
        media_type="audio/wav",
        headers={"Cache-Control": "no-store"},
    )


async def _watch_voice_authority(
    websocket: WebSocket,
    operator: Any,
    auth_session_id: str | None,
    revoked_event: asyncio.Event,
    revocation_guard: Event,
    on_revoke: Callable[[], None] | None = None,
) -> None:
    poll_seconds = max(float(settings.operator_auth_revocation_poll_seconds), 0.25)
    if isinstance(operator, CoachPhoneOperator):
        while True:
            await get_clock().sleep(poll_seconds)
            try:
                async with get_session() as db:
                    await require_current_coach_phone_owner(db, operator)
            except AuthFailure as exc:
                revoked_event.set()
                revocation_guard.set()
                if on_revoke is not None:
                    on_revoke()
                with suppress(Exception):
                    await websocket.close(code=4401, reason=exc.code)
                return
            except Exception:
                logger.exception("Voice WS phone-pairing validation failed; closing fail-closed")
                revoked_event.set()
                revocation_guard.set()
                if on_revoke is not None:
                    on_revoke()
                with suppress(Exception):
                    await websocket.close(code=1011, reason="auth_state_unavailable")
                return
    else:
        if not auth_session_id:
            return
        while True:
            await get_clock().sleep(poll_seconds)
            try:
                await authenticate_websocket_session(auth_session_id, touch=False)
            except AuthFailure as exc:
                revoked_event.set()
                revocation_guard.set()
                if on_revoke is not None:
                    on_revoke()
                with suppress(Exception):
                    await websocket.close(code=4401, reason=exc.code)
                return
            except Exception:
                logger.exception("Voice WS operator-session validation failed; closing fail-closed")
                revoked_event.set()
                revocation_guard.set()
                if on_revoke is not None:
                    on_revoke()
                with suppress(Exception):
                    await websocket.close(code=1011, reason="auth_state_unavailable")
                return


async def _refresh_voice_operator(operator: Any, auth_session_id: str | None) -> Any:
    if isinstance(operator, CoachPhoneOperator):
        async with get_session() as db:
            await require_current_coach_phone_owner(db, operator)
        return operator
    if auth_session_id:
        return await authenticate_websocket_session(operator.session_id, touch=True)
    return operator


@contextmanager
def _inference_proof_context(operator: Any):
    if isinstance(operator, CoachPhoneOperator):
        with coach_phone_inference(operator):
            yield
    else:
        yield


def _mime_extension(mime_type: str | None) -> str:
    lower = (mime_type or "").split(";")[0].strip().lower()
    mapping = {
        "audio/wav": "clip.wav",
        "audio/x-wav": "clip.wav",
        "audio/wave": "clip.wav",
        "audio/webm": "clip.webm",
        "audio/ogg": "clip.ogg",
        "audio/mp4": "clip.m4a",
        "audio/m4a": "clip.m4a",
        "audio/aac": "clip.aac",
        "audio/mpeg": "clip.mp3",
    }
    return mapping.get(lower, "clip.webm")


@ws_router.websocket("/voice")
async def websocket_voice(websocket: WebSocket):
    """Bidirectional voice WebSocket: streaming Hangar text + sentence-chunked Kokoro TTS + <50ms barge-in."""
    from src.api.ws import (
        _DONE,
        _OperatorSessionRevoked,
        _authorized_with_timeout,
        _build_agent,
        _run_agent_to_queue,
        _settle_cordis_clarification,
        _settle_cordis_reply,
    )

    try:
        operator = await authenticate_websocket(websocket)
    except AuthFailure as exc:
        await websocket.close(code=4401, reason=exc.code)
        return
    except Exception as exc:
        if not is_auth_storage_busy(exc):
            raise
        await websocket.close(code=1013, reason="auth_storage_busy")
        return

    await websocket.accept()
    send_lock = asyncio.Lock()
    auth_revoked = asyncio.Event()
    revocation_guard = Event()
    auth_session_id = (
        operator.session_id
        if (isinstance(operator, CoachPhoneOperator) or auth_enabled() or local_no_login_active())
        else None
    )

    active_turn_id: str | None = None
    active_turn_task: asyncio.Task[None] | None = None
    active_cancel_event: Event | None = None
    active_cordis_turn_ref: list[CordisTurn | None] = [None]

    def _signal_abort() -> None:
        if active_cancel_event is not None:
            active_cancel_event.set()
        if active_cordis_turn_ref[0] is not None:
            with suppress(Exception):
                active_cordis_turn_ref[0].cancel()
        if active_turn_task is not None and not active_turn_task.done():
            active_turn_task.cancel()

    watcher_task = asyncio.create_task(
        _watch_voice_authority(websocket, operator, auth_session_id, auth_revoked, revocation_guard, on_revoke=_signal_abort),
        name=f"ws-voice-auth:{operator.session_id[:8]}",
    )

    async def _send_frame(payload: dict[str, Any]) -> None:
        if auth_revoked.is_set():
            return
        async with send_lock:
            if auth_revoked.is_set():
                return
            with suppress(Exception):
                await websocket.send_text(json.dumps(payload))

    proactive_adapter: _VoiceProactiveAdapter | None = None
    if not isinstance(operator, CoachPhoneOperator):
        proactive_adapter = _VoiceProactiveAdapter(
            websocket=websocket,
            send_lock=send_lock,
            auth_revoked=auth_revoked,
            active_cordis_turn_ref=active_cordis_turn_ref,
        )
        ws_manager.connect(
            proactive_adapter,
            owner_principal_id=operator.principal.principal_id,
            operator_session_id=operator.session_id,
            allowed_types=frozenset({"proactive"}),
        )

    async def _cancel_active_turn(*, notify: bool = True, reason: str = "barge_in") -> None:
        nonlocal active_turn_id, active_turn_task, active_cancel_event
        turn_id = active_turn_id
        task = active_turn_task
        was_running = task is not None and not task.done()
        _signal_abort()
        if task is not None and not task.done():
            with suppress(asyncio.CancelledError, Exception):
                await task
        active_turn_id = None
        active_turn_task = None
        active_cancel_event = None
        active_cordis_turn_ref[0] = None
        if notify and was_running and turn_id is not None and not auth_revoked.is_set():
            await _send_frame({"type": "voice.interrupted", "turn_id": turn_id, "reason": reason})
            await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})

    async def _execute_voice_turn(
        *,
        turn_id: str,
        initial_text: str | None,
        audio_payload: dict[str, Any] | None,
        session_id: str | None,
        client_msg_id: str | None = None,
        voice: str | None,
        speed: float,
        speak: bool,
        language: str | None = None,
        cancel_event: Event,
        turn_operator: Any,
    ) -> None:
        active_cordis_turn: CordisTurn | None = None
        settled_or_blocked = False
        session: Any = None
        ingress: Any = None
        user_text = ""
        tts_queue: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue(maxsize=64)
        tts_worker_task: asyncio.Task[None] | None = None
        llm_request_id: str | None = None
        legacy_turn_held = False
        agent_future: asyncio.Future[Any] | None = None
        effective_language: str | None = _normalize_voice_language(language)
        tts_epoch = 0

        def _drain_tts_queue() -> None:
            nonlocal tts_epoch
            tts_epoch += 1
            while True:
                try:
                    tts_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break

        async def _block_turn(reason: str) -> None:
            nonlocal settled_or_blocked
            if active_cordis_turn is not None and not settled_or_blocked:
                settled_or_blocked = True
                with suppress(Exception):
                    await active_cordis_turn.settle("blocked", reason=reason)

        async def _tts_worker() -> None:
            seq = 0
            while True:
                item = await tts_queue.get()
                if item is None or cancel_event.is_set() or auth_revoked.is_set():
                    break
                item_epoch, sentence = item
                if item_epoch != tts_epoch:
                    continue
                try:
                    wav_bytes = await voice_service_client.synthesize(
                        sentence,
                        voice=voice,
                        speed=speed,
                        language=effective_language,
                    )
                except VoiceServiceError as exc:
                    if item_epoch == tts_epoch and not cancel_event.is_set() and not auth_revoked.is_set():
                        safe_tts_err = await _scrub_voice_text(
                            exc.message,
                            active_cordis_turn,
                            max_len=500,
                        )
                        await _send_frame({
                            "type": "voice.tts_error",
                            "turn_id": turn_id,
                            "code": exc.code,
                            "message": safe_tts_err,
                        })
                    continue
                if cancel_event.is_set() or auth_revoked.is_set():
                    break
                if item_epoch != tts_epoch:
                    continue
                seq += 1
                await _send_frame({
                    "type": "voice.audio_chunk",
                    "turn_id": turn_id,
                    "seq": seq,
                    "text": sentence,
                    "mime_type": "audio/wav",
                    "audio_base64": base64.b64encode(wav_bytes).decode("ascii"),
                })

        try:
            user_text = (initial_text or "").strip()
            if audio_payload is not None:
                await _send_frame({"type": "voice.status", "state": "transcribing", "turn_id": turn_id})
                try:
                    stt_result = await _authorized_with_timeout(
                        voice_service_client.transcribe(
                            audio_payload["audio_bytes"],
                            filename=audio_payload["filename"],
                            content_type=audio_payload["mime_type"],
                            language=audio_payload["language"],
                        ),
                        auth_revoked,
                        timeout=30.0,
                    )
                except _OperatorSessionRevoked:
                    return
                except asyncio.TimeoutError:
                    await _send_frame({"type": "voice.error", "turn_id": turn_id, "code": "voice_stt_timeout", "message": "Speech transcription timed out."})
                    await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                    return
                except VoiceServiceError as exc:
                    await _send_frame({"type": "voice.error", "turn_id": turn_id, "code": exc.code, "message": exc.message})
                    await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                    return
                if cancel_event.is_set() or auth_revoked.is_set():
                    return
                user_text = str(stt_result.get("text") or "").strip()
                if effective_language is None:
                    effective_language = _normalize_voice_language(stt_result.get("language"))
                transcript_frame: dict[str, Any] = {
                    "type": "voice.transcript",
                    "turn_id": turn_id,
                    "session_id": session_id,
                    "text": user_text,
                    "language": stt_result.get("language") or "en",
                }
                if client_msg_id is not None:
                    transcript_frame["client_msg_id"] = client_msg_id
                await _send_frame(transcript_frame)
                if not user_text:
                    empty_final: dict[str, Any] = {
                        "type": "voice.final",
                        "turn_id": turn_id,
                        "session_id": session_id,
                        "content": "",
                    }
                    if client_msg_id is not None:
                        empty_final["client_msg_id"] = client_msg_id
                    await _send_frame(empty_final)
                    await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                    return
            try:
                validate_chat_message(user_text)
            except ChatIngressValidationError as exc:
                await _send_frame({
                    "type": "voice.error",
                    "turn_id": turn_id,
                    "code": exc.code,
                    "message": exc.message,
                })
                await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                return

            session = await session_manager.get_for_ingress(
                session_id,
                owner_principal_id=turn_operator.principal.principal_id,
            )
            if proactive_adapter is not None:
                ws_manager.bind_conversation(proactive_adapter, session.id)
            chat_principal = _bind_chat_principal(
                session.id,
                principal=bind_operator_principal(turn_operator, session.id),
            )
            chat_status, chat_loop, legacy_turn_held = await enter_chat_route()
            if chat_loop == "blocked":
                await _send_frame({
                    "type": "voice.error",
                    "turn_id": turn_id,
                    "session_id": session.id,
                    "code": str(chat_status.get("reason") or "chat_runtime_blocked"),
                    "message": "Seraph chat runtime is currently unavailable.",
                })
                return

            try:
                ingress = build_chat_ingress_envelope(
                    message=user_text,
                    session_id=session.id,
                    principal=chat_principal,
                    operator_session_id=turn_operator.session_id,
                    transport="websocket",
                    client_message_id=client_msg_id,
                    idempotency_key=None if client_msg_id is not None else f"voice:{turn_id}",
                )
            except ChatIngressValidationError as exc:
                await _send_frame({
                    "type": "voice.error",
                    "turn_id": turn_id,
                    "session_id": session.id,
                    "code": exc.code,
                    "message": exc.message,
                })
                await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                return
            profile = await get_or_create_profile()
            is_onboarding = not profile.onboarding_completed
            runtime_path = "onboarding_agent" if is_onboarding else "chat_agent"
            direct = should_use_direct_local_chat(
                user_text,
                runtime_path=runtime_path,
                is_onboarding=is_onboarding,
            )
            if direct and (route_err := await direct_local_chat_route_error(runtime_path=runtime_path)):
                await _send_frame({
                    "type": "voice.error",
                    "turn_id": turn_id,
                    "session_id": session.id,
                    "code": route_err,
                    "message": route_err,
                })
                return

            if chat_loop == "cordis":
                expected_profile = "direct" if direct else ("onboarding" if is_onboarding else "agent")
                try:
                    turn, _replayed = await CordisTurn.admit(
                        operator=turn_operator,
                        conversation_session_id=session.id,
                        message_id=ingress.message_id,
                        profile=expected_profile,
                        timeout_seconds=min(settings.agent_chat_timeout, 60) if direct else settings.agent_chat_timeout,
                    )
                    active_cordis_turn = turn
                    active_cordis_turn_ref[0] = turn
                except TurnBlocked as exc:
                    await _send_frame({
                        "type": "voice.error",
                        "turn_id": turn_id,
                        "session_id": session.id,
                        "code": exc.reason_code,
                        "message": turn_blocked_message(exc.reason_code),
                    })
                    return

                if active_cordis_turn is None:
                    is_dup = await replayed_ingress_is_duplicate(
                        operator=turn_operator,
                        conversation_session_id=session.id,
                        message_id=ingress.message_id,
                        metadata_json=chat_ingress_metadata(ingress),
                    )
                    code = "chat_message_duplicate" if is_dup else "agent_turn_replayed"
                    msg = (
                        "This message was already accepted for this session."
                        if is_dup
                        else turn_blocked_message("agent_turn_replayed")
                    )
                    await _send_frame({
                        "type": "voice.error",
                        "turn_id": turn_id,
                        "session_id": session.id,
                        "code": code,
                        "message": msg,
                    })
                    await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                    return

                try:
                    _, duplicate = await session_manager.reserve_ingress_message(
                        session.id,
                        user_text,
                        message_id=ingress.message_id,
                        metadata_json=chat_ingress_metadata(ingress),
                    )
                except MessageIngressConflictError:
                    await _block_turn("chat_message_identity_conflict")
                    await _send_frame({
                        "type": "voice.error",
                        "turn_id": turn_id,
                        "session_id": session.id,
                        "code": "chat_message_identity_conflict",
                        "message": "This message ID was already used with different content.",
                    })
                    await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                    return
                if duplicate:
                    await _block_turn("chat_message_duplicate")
                    await _send_frame({
                        "type": "voice.error",
                        "turn_id": turn_id,
                        "session_id": session.id,
                        "code": "chat_message_duplicate",
                        "message": "This message was already accepted for this session.",
                    })
                    await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                    return
            else:
                try:
                    _, duplicate = await session_manager.reserve_ingress_message(
                        session.id,
                        user_text,
                        message_id=ingress.message_id,
                        metadata_json=chat_ingress_metadata(ingress),
                    )
                except MessageIngressConflictError:
                    await _send_frame({
                        "type": "voice.error",
                        "turn_id": turn_id,
                        "session_id": session.id,
                        "code": "chat_message_identity_conflict",
                        "message": "This message ID was already used with different content.",
                    })
                    await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                    return
                if duplicate:
                    await _send_frame({
                        "type": "voice.error",
                        "turn_id": turn_id,
                        "session_id": session.id,
                        "code": "chat_message_duplicate",
                        "message": "This message was already accepted for this session.",
                    })
                    await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
                    return
            await log_chat_ingress_event(session_id=session.id, envelope=ingress, status="accepted")
            if audio_payload is None and client_msg_id is not None:
                await _send_frame({
                    "type": "voice.transcript",
                    "turn_id": turn_id,
                    "session_id": session.id,
                    "text": user_text,
                    "client_msg_id": client_msg_id,
                })
            with suppress(Exception):
                context_manager.update_last_interaction()

            if speak:
                tts_worker_task = track_task(_tts_worker(), name=f"voice-tts:{turn_id[:8]}")
            await _send_frame({"type": "voice.status", "state": "thinking", "turn_id": turn_id, "session_id": session.id})

            sentence_buffer = ""
            queued_sentences: list[str] = []
            final_result = ""
            attested_lock = Lock()
            attested_events: list[AttestedStreamEvent] = []
            attested_latest: AttestedStreamEvent | None = None
            attested_terminal: AttestedStreamEvent | None = None
            attested_closed = False

            def _on_attested_event(event: AttestedStreamEvent) -> None:
                nonlocal attested_latest, attested_terminal
                with attested_lock:
                    if attested_closed:
                        return
                    if attested_terminal is not None:
                        if attested_terminal.verification_state is StreamVerificationState.RECEIPT_FAILED:
                            return
                        if event.is_terminal:
                            attested_events.append(event)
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
                        return
                    attested_events.append(event)
                    attested_latest = event
                    if event.is_terminal:
                        attested_terminal = event

            def _attested_snapshot(
                *,
                close: bool = False,
            ) -> tuple[bool, AttestedStreamEvent | None, AttestedStreamEvent | None]:
                nonlocal attested_closed
                with attested_lock:
                    if close:
                        attested_closed = True
                    return bool(attested_events), attested_latest, attested_terminal

            async def _send_attested_retraction(
                reason_code: str,
                failed_event: AttestedStreamEvent | None = None,
                *,
                had_events: bool = True,
            ) -> None:
                nonlocal sentence_buffer
                sentence_buffer = ""
                queued_sentences.clear()
                _drain_tts_queue()
                if failed_event is not None and failed_event.verification_state is StreamVerificationState.RECEIPT_FAILED:
                    wire_fields = failed_event.to_wire_fields()
                else:
                    wire_fields = {
                        "verification_state": StreamVerificationState.RECEIPT_FAILED.value,
                        "retract_stream": True,
                        "reason_code": reason_code,
                    }
                message = (
                    "NEAR receipt verification failed; streamed output was retracted."
                    if had_events
                    else "NEAR attestation denied; no output was sent."
                )
                await _send_frame({
                    "type": "voice.error",
                    "turn_id": turn_id,
                    "session_id": session.id if session is not None else session_id,
                    "code": reason_code,
                    "message": message,
                    **wire_fields,
                })
                await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})

            async def _on_safe_delta(safe_delta: str) -> None:
                nonlocal sentence_buffer
                if not safe_delta or cancel_event.is_set() or auth_revoked.is_set():
                    return
                had_attested, latest_ev, terminal_ev = _attested_snapshot()
                if (
                    terminal_ev is not None
                    and terminal_ev.verification_state is not StreamVerificationState.RECEIPT_VERIFIED
                ):
                    return
                delta_frame: dict[str, Any] = {
                    "type": "voice.delta",
                    "turn_id": turn_id,
                    "session_id": session.id,
                    "content": safe_delta,
                }
                if had_attested and latest_ev is not None:
                    delta_frame.update(latest_ev.to_wire_fields())
                await _send_frame(delta_frame)
                # ADR-042 D4: withhold TTS synthesis until terminal RECEIPT_VERIFIED.
                if speak and not had_attested:
                    sentence_buffer += safe_delta
                    ready_sentences, sentence_buffer = extract_speakable_sentences(sentence_buffer, flush=False)
                    for sentence in ready_sentences:
                        if cancel_event.is_set() or auth_revoked.is_set():
                            break
                        recheck_had, _recheck_latest, recheck_term = _attested_snapshot()
                        if recheck_had and not (
                            recheck_term is not None
                            and recheck_term.verification_state is StreamVerificationState.RECEIPT_VERIFIED
                            and recheck_term.tts_eligible
                        ):
                            sentence_buffer = ""
                            break
                        queued_sentences.append(sentence)
                        await tts_queue.put((tts_epoch, sentence))

            started_at = get_clock().perf_counter()
            llm_request_id = f"voice-ws:{session.id}:{started_at}"
            _register_request(llm_request_id)
            ctx_tokens = set_runtime_context(
                session.id,
                get_current_approval_mode(),
                trust_principal=chat_principal,
            )
            rev_token = set_revocation_guard(revocation_guard)
            req_token = set_current_llm_request_id(llm_request_id)
            op_token = set_runtime_operator(turn_operator)
            cancel_token = set_own_server_stream_cancel_event(cancel_event)
            attested_token = set_attested_stream_event_callback(_on_attested_event)

            try:
                if direct:
                    streamed_parts: list[str] = []
                    emitted_safe_chars = 0

                    async def _pump_direct() -> str:
                        nonlocal emitted_safe_chars
                        with _inference_proof_context(turn_operator):
                            async with aclosing(stream_direct_local_chat(
                                user_text,
                                runtime_path=runtime_path,
                                is_onboarding=is_onboarding,
                                session_id=session.id,
                            )) as direct_stream:
                                async for delta in direct_stream:
                                    if cancel_event.is_set() or auth_revoked.is_set():
                                        break
                                    _had, _latest, terminal_ev = _attested_snapshot()
                                    if (
                                        terminal_ev is not None
                                        and terminal_ev.verification_state is not StreamVerificationState.RECEIPT_VERIFIED
                                    ):
                                        continue
                                    streamed_parts.append(delta)
                                    safe_delta, emitted_safe_chars = await redact_secrets_for_streaming_snapshot(
                                        "".join(streamed_parts),
                                        emitted_safe_chars,
                                    )
                                    await _on_safe_delta(safe_delta)
                        return "".join(streamed_parts).strip()

                    final_result = await _authorized_with_timeout(
                        _pump_direct(),
                        auth_revoked,
                        timeout=direct_chat_turn_timeout(),
                    )
                else:
                    agent, built_onboarding, specialist_names = await _build_agent(
                        session.id,
                        user_text,
                        owner_principal_id=turn_operator.principal.principal_id,
                        owner_session_id=turn_operator.session_id,
                        trust_principal=chat_principal,
                    )
                    if not isinstance(specialist_names, set):
                        specialist_names = set(specialist_names or ())
                    if active_cordis_turn is not None and active_cordis_turn.profile != ("onboarding" if built_onboarding else "agent"):
                        await _block_turn("agent_turn_profile_changed")
                        await _send_frame({
                            "type": "voice.error",
                            "turn_id": turn_id,
                            "session_id": session.id,
                            "code": "agent_turn_profile_changed",
                            "message": turn_blocked_message("agent_turn_profile_changed"),
                        })
                        return
                    runner = active_cordis_turn.bind(agent) if active_cordis_turn is not None else agent
                    queue: asyncio.Queue = asyncio.Queue()
                    loop = asyncio.get_running_loop()
                    stream_closed = Event()

                    def _emit_stream_delta(chunk: str) -> None:
                        if chunk and not auth_revoked.is_set() and not stream_closed.is_set() and not cancel_event.is_set():
                            with suppress(RuntimeError):
                                loop.call_soon_threadsafe(queue.put_nowait, (_VOICE_DELTA, chunk))

                    delta_token = set_own_server_stream_delta_callback(_emit_stream_delta)
                    with _inference_proof_context(turn_operator):
                        run_ctx = contextvars.copy_context()
                    reset_own_server_stream_delta_callback(delta_token)
                    agent_future = loop.run_in_executor(None, run_ctx.run, _run_agent_to_queue, runner, user_text, queue, loop)

                    async def _drain_agent() -> str:
                        nonlocal sentence_buffer
                        agent_streamed_parts: list[str] = []
                        agent_emitted_chars = 0
                        collected_final = ""
                        step_num = 0
                        while True:
                            if cancel_event.is_set() or auth_revoked.is_set():
                                break
                            step = await queue.get()
                            if step is _DONE:
                                break
                            if isinstance(step, Exception):
                                raise step
                            if isinstance(step, tuple) and len(step) == 2 and step[0] is _VOICE_DELTA:
                                agent_streamed_parts.append(str(step[1]))
                                snapshot = "".join(agent_streamed_parts)
                                if active_cordis_turn is not None:
                                    snapshot = active_cordis_turn.sensitive.scrub(snapshot)
                                safe_delta, agent_emitted_chars = await redact_secrets_for_streaming_snapshot(
                                    snapshot,
                                    agent_emitted_chars,
                                )
                                await _on_safe_delta(safe_delta)
                            elif isinstance(step, ToolCall) and step.name != "final_answer":
                                agent_streamed_parts.clear()
                                agent_emitted_chars = 0
                                sentence_buffer = ""
                                queued_sentences.clear()
                                _drain_tts_queue()
                                step_num += 1
                                raw_summary = format_tool_call_summary(
                                    str(step.name),
                                    step.arguments if isinstance(step.arguments, dict) else {},
                                    specialist_names,
                                )
                                safe_summary = await _scrub_voice_text(
                                    raw_summary,
                                    active_cordis_turn,
                                    max_len=1000,
                                )
                                if not auth_revoked.is_set() and not cancel_event.is_set():
                                    await _send_frame({
                                        "type": "voice.tool_call",
                                        "turn_id": turn_id,
                                        "session_id": session.id,
                                        "tool_name": str(step.name),
                                        "summary": safe_summary,
                                        "step": step_num,
                                    })
                            elif isinstance(step, ActionStep) and step.observations and not step.is_final_answer:
                                agent_streamed_parts.clear()
                                agent_emitted_chars = 0
                                sentence_buffer = ""
                                queued_sentences.clear()
                                _drain_tts_queue()
                                step_num += 1
                                tool_calls = getattr(step, "tool_calls", None) or ()
                                tool_name = str(getattr(tool_calls[-1], "name", "") or "") if tool_calls else ""
                                safe_obs = await _scrub_voice_text(
                                    str(step.observations),
                                    active_cordis_turn,
                                    max_len=1500,
                                )
                                if not auth_revoked.is_set() and not cancel_event.is_set():
                                    await _send_frame({
                                        "type": "voice.tool_result",
                                        "turn_id": turn_id,
                                        "session_id": session.id,
                                        "tool_name": tool_name,
                                        "content": safe_obs,
                                        "step": step_num,
                                    })
                            elif isinstance(step, FinalAnswerStep):
                                raw_final = str(step.output)
                                if active_cordis_turn is not None:
                                    raw_final = active_cordis_turn.sensitive.scrub(raw_final)
                                collected_final = raw_final
                        return collected_final

                    try:
                        final_result = await _authorized_with_timeout(
                            _drain_agent(),
                            auth_revoked,
                            timeout=settings.agent_chat_timeout,
                        )
                    finally:
                        stream_closed.set()
            finally:
                reset_attested_stream_event_callback(attested_token)
                reset_own_server_stream_cancel_event(cancel_token)
                reset_runtime_operator(op_token)
                reset_current_llm_request_id(req_token)
                reset_revocation_guard(rev_token)
                reset_runtime_context(ctx_tokens)

            if auth_revoked.is_set():
                await _block_turn("native_original_root_inactive")
                return
            if cancel_event.is_set():
                await _block_turn("voice_barge_in")
                return

            had_attested, _latest_attested, terminal_attested = _attested_snapshot(close=True)
            if had_attested and (
                terminal_attested is None
                or terminal_attested.verification_state is not StreamVerificationState.RECEIPT_VERIFIED
            ):
                reason_code = (
                    terminal_attested.reason_code
                    if terminal_attested is not None and terminal_attested.reason_code
                    else "near_tee_receipt_verification_failed"
                )
                await _block_turn(reason_code)
                await _send_attested_retraction(reason_code, terminal_attested, had_events=True)
                return

            final_result = await redact_secrets_in_text(final_result, fail_closed=True)
            if auth_revoked.is_set():
                await _block_turn("native_original_root_inactive")
                return
            if cancel_event.is_set():
                await _block_turn("voice_barge_in")
                return

            if speak:
                if final_result:
                    recheck_had, _recheck_latest, recheck_term = _attested_snapshot()
                    tts_allowed = (not recheck_had) or (
                        recheck_term is not None
                        and recheck_term.verification_state is StreamVerificationState.RECEIPT_VERIFIED
                        and recheck_term.tts_eligible
                    )
                    if tts_allowed:
                        all_final_sentences, _ = extract_speakable_sentences(final_result, flush=True)
                        for sentence in all_final_sentences[len(queued_sentences):]:
                            if cancel_event.is_set() or auth_revoked.is_set():
                                break
                            await tts_queue.put((tts_epoch, sentence))
                await tts_queue.put(None)
                if tts_worker_task is not None:
                    await _authorized_with_timeout(tts_worker_task, auth_revoked, timeout=60.0)

            if auth_revoked.is_set():
                await _block_turn("native_original_root_inactive")
                return
            if cancel_event.is_set():
                await _block_turn("voice_barge_in")
                return

            assistant_msg_id = assistant_message_id_for_ingress(ingress)
            assistant_meta = chat_assistant_metadata(ingress, message_id=assistant_msg_id)
            if active_cordis_turn is not None:
                settled_or_blocked = True
                settle_reason = await _settle_cordis_reply(
                    active_cordis_turn,
                    session.id,
                    final_result,
                    assistant_msg_id,
                    assistant_meta,
                    direct=direct,
                )
                if settle_reason is not None:
                    await _send_frame({
                        "type": "voice.error",
                        "turn_id": turn_id,
                        "session_id": session.id,
                        "code": settle_reason,
                        "message": turn_blocked_message(settle_reason),
                    })
                    return
            else:
                await session_manager.add_message(
                    session.id,
                    "assistant",
                    final_result,
                    metadata_json=assistant_meta,
                    message_id=assistant_msg_id,
                )

            final_frame: dict[str, Any] = {
                "type": "voice.final",
                "turn_id": turn_id,
                "session_id": session.id,
                "content": final_result,
            }
            if terminal_attested is not None:
                final_frame.update(terminal_attested.to_wire_fields())
            if client_msg_id is not None:
                final_frame["client_msg_id"] = client_msg_id
            await _send_frame(final_frame)
            await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
        except _OperatorSessionRevoked:
            await _block_turn("native_original_root_inactive")
        except RuntimeRevokedError:
            auth_revoked.set()
            revocation_guard.set()
            cancel_event.set()
            if active_cordis_turn is not None:
                with suppress(Exception):
                    active_cordis_turn.cancel()
            await _block_turn("native_original_root_inactive")
            with suppress(Exception):
                await websocket.close(code=4401, reason="session_revoked")
        except asyncio.TimeoutError:
            await _block_turn("agent_turn_timed_out")
            had_attested, _latest_attested, terminal_attested = _attested_snapshot(close=True)
            if had_attested:
                reason_code = (
                    terminal_attested.reason_code
                    if terminal_attested is not None and terminal_attested.reason_code
                    else "agent_turn_timed_out"
                )
                await _send_attested_retraction(reason_code, terminal_attested, had_events=True)
                return
            await _send_frame({
                "type": "voice.error",
                "turn_id": turn_id,
                "code": "agent_turn_timed_out",
                "message": "Voice turn timed out waiting for model response.",
            })
        except asyncio.CancelledError:
            await _block_turn("native_original_root_inactive" if auth_revoked.is_set() else "voice_barge_in")
            raise
        except (SessionNotFoundError, SessionOwnerMismatchError, ConversationIdentityError, ChatAuthorityError) as exc:
            await _block_turn("voice_session_error")
            await _send_frame({
                "type": "voice.error",
                "turn_id": turn_id,
                "code": getattr(exc, "code", "voice_session_error"),
                "message": str(exc),
            })
        except ApprovalRequired as exc:
            raw_resume_text = (
                active_cordis_turn.build_approval_resume_message(user_text, paused_tool=exc.tool_name)
                if active_cordis_turn is not None else user_text
            )
            await _block_turn("approval_required")
            resume_text = await _scrub_voice_text(raw_resume_text, active_cordis_turn)
            safe_summary = await _scrub_voice_text(exc.summary, active_cordis_turn, max_len=1000)
            safe_content = await _scrub_voice_text(
                f"{exc.summary}\n\nThis is a high-risk action. Approve it in chat to continue automatically.",
                active_cordis_turn,
                max_len=1500,
            )
            await approval_repository.merge_details(
                exc.approval_id,
                {"resume_message": resume_text},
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
                summary=safe_summary,
            )
            if not auth_revoked.is_set() and not cancel_event.is_set():
                await _send_frame({
                    "type": "voice.approval_requested",
                    "turn_id": turn_id,
                    "session_id": session.id if session is not None else exc.session_id,
                    "approval_id": exc.approval_id,
                    "tool_name": exc.tool_name,
                    "risk_level": exc.risk_level,
                    "summary": safe_summary,
                    "content": safe_content,
                    **approval_metadata,
                })
                await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
        except ClarificationRequired as exc:
            if auth_revoked.is_set() or cancel_event.is_set():
                await _block_turn("native_original_root_inactive" if auth_revoked.is_set() else "voice_barge_in")
                return
            had_attested, _latest_attested, terminal_attested = _attested_snapshot(close=True)
            if had_attested and (
                terminal_attested is None
                or terminal_attested.verification_state is not StreamVerificationState.RECEIPT_VERIFIED
            ):
                reason_code = (
                    terminal_attested.reason_code
                    if terminal_attested is not None and terminal_attested.reason_code
                    else "near_tee_receipt_verification_failed"
                )
                await _block_turn(reason_code)
                await _send_attested_retraction(reason_code, terminal_attested, had_events=True)
                return
            rendered = await _scrub_voice_text(exc.render_message(), active_cordis_turn)
            safe_question = await _scrub_voice_text(exc.question, active_cordis_turn)
            safe_reason = await _scrub_voice_text(exc.reason, active_cordis_turn) if exc.reason else None
            safe_options = (
                [await _scrub_voice_text(str(opt), active_cordis_turn) for opt in exc.options]
                if exc.options
                else None
            )
            if auth_revoked.is_set() or cancel_event.is_set():
                await _block_turn("native_original_root_inactive" if auth_revoked.is_set() else "voice_barge_in")
                return
            target_session_id = session.id if session is not None else session_id
            clarification_message_id = (
                assistant_message_id_for_ingress(ingress, suffix="clarification")
                if ingress is not None
                else None
            )
            meta_json = (
                chat_assistant_metadata(
                    ingress,
                    message_id=clarification_message_id,
                    display_role="clarification",
                    extra={
                        "question": safe_question,
                        "reason": safe_reason,
                        "options": safe_options,
                    },
                )
                if ingress is not None and clarification_message_id is not None
                else json.dumps({
                    "display_role": "clarification",
                    "question": safe_question,
                    "reason": safe_reason,
                    "options": safe_options,
                })
            )
            if active_cordis_turn is not None:
                settled_or_blocked = True
                await _settle_cordis_clarification(active_cordis_turn)(
                    target_session_id,
                    "assistant",
                    rendered,
                    metadata_json=meta_json,
                    message_id=clarification_message_id,
                )
            elif target_session_id is not None:
                await session_manager.add_message(
                    target_session_id,
                    "assistant",
                    rendered,
                    metadata_json=meta_json,
                    message_id=clarification_message_id,
                )
            await audit_repository.log_event(
                session_id=target_session_id,
                actor="agent",
                event_type="clarification_requested",
                tool_name="clarify",
                risk_level="low",
                policy_mode=get_current_tool_policy_mode(),
                summary=safe_question,
                details={
                    "reason": safe_reason,
                    "options": safe_options,
                },
            )
            if not auth_revoked.is_set():
                await _send_frame({
                    "type": "voice.clarification_requested",
                    "turn_id": turn_id,
                    "session_id": target_session_id,
                    "content": rendered,
                    "question": safe_question,
                    "reason": safe_reason,
                    "options": safe_options,
                })
                await _send_frame({"type": "voice.status", "state": "idle", "turn_id": turn_id})
        except Exception as exc:
            had_attested, _latest_attested, terminal_attested = _attested_snapshot(close=True)
            if had_attested or isinstance(exc, NearAttestationDenied):
                reason_code = (
                    terminal_attested.reason_code
                    if terminal_attested is not None and terminal_attested.reason_code
                    else getattr(exc, "code", None) or "near_tee_receipt_verification_failed"
                )
                await _block_turn(reason_code)
                await _send_attested_retraction(reason_code, terminal_attested, had_events=had_attested)
                return
            turn_reason = turn_failure_reason(exc) if active_cordis_turn is not None else None
            await _block_turn(turn_reason or "agent_turn_failed")
            own_fields = None if turn_reason else own_server_failure_fields(exc)
            raw_err = (
                turn_blocked_message(turn_reason, active_cordis_turn)
                if turn_reason
                else (own_fields["content"] if own_fields else f"Voice turn error: {exc}")
            )
            if active_cordis_turn is not None:
                raw_err = active_cordis_turn.sensitive.scrub_text(raw_err)
            safe_error = await redact_secrets_in_text(raw_err, fail_closed=True)
            if not auth_revoked.is_set():
                await _send_frame({
                    "type": "voice.error",
                    "turn_id": turn_id,
                    "code": turn_reason or "voice_turn_failed",
                    "message": safe_error,
                })
        finally:
            nonlocal active_turn_id, active_turn_task, active_cancel_event
            if active_turn_id == turn_id:
                active_turn_id = None
                active_turn_task = None
                active_cancel_event = None
            if agent_future is not None and not agent_future.done():
                with suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(agent_future), timeout=2.0)
            if legacy_turn_held:
                with suppress(Exception):
                    legacy_turns.leave(AGENT_LOOP_DOMAIN)
            if llm_request_id is not None:
                _finish_request(llm_request_id)
            if tts_worker_task is not None and not tts_worker_task.done():
                tts_worker_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await tts_worker_task
            if active_cordis_turn is not None:
                active_cordis_turn.sensitive.clear()
            if active_cordis_turn_ref[0] is active_cordis_turn:
                active_cordis_turn_ref[0] = None

    async def _receive_authorized() -> str | None:
        recv_task = asyncio.create_task(websocket.receive_text(), name="ws-voice-recv")
        rev_task = asyncio.create_task(auth_revoked.wait(), name="ws-voice-revoked")
        try:
            done, _ = await get_clock().wait({recv_task, rev_task}, return_when=asyncio.FIRST_COMPLETED)
            if rev_task in done and auth_revoked.is_set():
                return None
            return await recv_task
        finally:
            for pending in (recv_task, rev_task):
                if not pending.done():
                    pending.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await pending

    try:
        while True:
            if auth_revoked.is_set():
                break
            raw = await _receive_authorized()
            if raw is None:
                break
            try:
                operator = await _refresh_voice_operator(operator, auth_session_id)
                if proactive_adapter is not None:
                    ws_manager.bind_operator(
                        proactive_adapter,
                        owner_principal_id=operator.principal.principal_id,
                        operator_session_id=operator.session_id,
                    )
            except AuthFailure as exc:
                auth_revoked.set()
                revocation_guard.set()
                _signal_abort()
                with suppress(Exception):
                    await websocket.close(code=4401, reason=exc.code)
                break
            except Exception:
                logger.exception("Voice WebSocket auth refresh failed; closing fail-closed")
                auth_revoked.set()
                revocation_guard.set()
                _signal_abort()
                with suppress(Exception):
                    await websocket.close(code=1011, reason="auth_state_unavailable")
                break

            try:
                frame = json.loads(raw)
            except ValueError:
                await _send_frame({"type": "voice.error", "code": "voice_frame_invalid", "message": "Invalid JSON frame."})
                continue
            if not isinstance(frame, dict):
                await _send_frame({"type": "voice.error", "code": "voice_frame_invalid", "message": "Frame must be an object."})
                continue

            msg_type = str(frame.get("type") or "").strip()
            if msg_type == "voice.ping":
                await _send_frame({"type": "voice.pong"})
                continue

            if msg_type == "voice.barge_in":
                requested_turn_id = frame.get("turn_id")
                if (
                    isinstance(requested_turn_id, str)
                    and requested_turn_id.strip()
                    and requested_turn_id.strip() != active_turn_id
                ):
                    continue
                await _cancel_active_turn(notify=True, reason="barge_in")
                continue

            if msg_type in {"voice.turn", "voice.audio"}:
                await _cancel_active_turn(notify=True, reason="superseded")
                turn_id = uuid.uuid4().hex
                session_id = frame.get("session_id")
                if isinstance(session_id, str):
                    session_id = session_id.strip() or None
                else:
                    session_id = None
                try:
                    client_msg_id = _normalize_client_msg_id(frame.get("client_msg_id"))
                except ChatIngressValidationError as exc:
                    await _send_frame({
                        "type": "voice.error",
                        "turn_id": turn_id,
                        "code": exc.code,
                        "message": exc.message,
                    })
                    continue
                voice = frame.get("voice") if isinstance(frame.get("voice"), str) else None
                try:
                    speed = float(frame.get("speed", 1.0))
                except (TypeError, ValueError):
                    speed = 1.0
                if not math.isfinite(speed):
                    speed = 1.0
                speak = bool(frame.get("speak", True))
                language = _normalize_voice_language(frame.get("language"))

                initial_text: str | None = None
                audio_payload: dict[str, Any] | None = None
                if msg_type == "voice.audio":
                    b64 = frame.get("audio_base64")
                    if not isinstance(b64, str) or not b64 or len(b64) > _MAX_WS_B64_AUDIO_LEN:
                        await _send_frame({"type": "voice.error", "turn_id": turn_id, "code": "voice_audio_invalid", "message": "Audio frame is missing or exceeds limit."})
                        continue
                    try:
                        audio_bytes = base64.b64decode(b64, validate=True)
                    except Exception:
                        await _send_frame({"type": "voice.error", "turn_id": turn_id, "code": "voice_audio_invalid", "message": "Audio base64 encoding is invalid."})
                        continue
                    if not audio_bytes or len(audio_bytes) > _MAX_WS_RAW_AUDIO_BYTES:
                        await _send_frame({"type": "voice.error", "turn_id": turn_id, "code": "voice_audio_invalid", "message": "Audio frame is empty or exceeds 10 MB WS limit."})
                        continue
                    mime_type = frame.get("mime_type") if isinstance(frame.get("mime_type"), str) else "audio/webm"
                    audio_payload = {
                        "audio_bytes": audio_bytes,
                        "filename": _mime_extension(mime_type),
                        "mime_type": mime_type,
                        "language": language,
                    }
                else:
                    raw_text = frame.get("text")
                    if not isinstance(raw_text, str) or not raw_text.strip():
                        await _send_frame({"type": "voice.error", "turn_id": turn_id, "code": "voice_text_empty", "message": "Voice turn text must not be blank."})
                        continue
                    initial_text = raw_text.strip()

                cancel_event = Event()
                active_turn_id = turn_id
                active_cancel_event = cancel_event
                active_turn_task = asyncio.create_task(
                    _execute_voice_turn(
                        turn_id=turn_id,
                        initial_text=initial_text,
                        audio_payload=audio_payload,
                        session_id=session_id,
                        client_msg_id=client_msg_id,
                        voice=voice,
                        speed=speed,
                        speak=speak,
                        language=language,
                        cancel_event=cancel_event,
                        turn_operator=operator,
                    ),
                    name=f"ws-voice-turn:{turn_id[:8]}",
                )
                continue

            await _send_frame({"type": "voice.error", "code": "voice_type_unknown", "message": f"Unsupported voice message type: {msg_type}"})
    except WebSocketDisconnect:
        pass
    finally:
        if proactive_adapter is not None:
            ws_manager.disconnect(proactive_adapter)
        await _cancel_active_turn(notify=False, reason="disconnect")
        if not watcher_task.done():
            watcher_task.cancel()
            with suppress(asyncio.CancelledError):
                await watcher_task

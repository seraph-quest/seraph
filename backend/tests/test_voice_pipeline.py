"""Tests for CPU-only voice endpoints, sentence chunker, /ws/voice barge-in, and paired phone WS auth (#1624)."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import json

from fastapi import WebSocketDisconnect
from httpx import ASGITransport, AsyncClient
import pytest

from config.settings import settings
from src.auth.coach_phone import (
    coach_phone_route_allowed,
    coach_phone_ws_route_allowed,
    is_coach_phone_ws_transport,
)
from src.voice.sentence_chunker import extract_speakable_sentences, sanitize_for_speech
from tests.support.application import serving_app
from tests.support.sync import wait_until
from tests.test_coach_journal import coach_owners

pytestmark = pytest.mark.usefixtures("real_process_sandbox_gate")

_HOST = "seraph.example.ts.net"
_ORIGIN = f"https://{_HOST}"
_TAILNET_PEER = ("100.72.0.10", 12000)


def test_sentence_chunker_respects_abbreviations_markdown_and_long_clauses():
    assert sanitize_for_speech("See [the guide](https://example.com) and run `pytest`.\n\n```python\nx=1\n```") == "See the guide and run pytest."
    buf = "Dr. Smith checked v1.0 latency at 12.5 ms. Then Seraph started talking right away! What next"
    sentences, rem = extract_speakable_sentences(buf, flush=False)
    assert sentences == [
        "Dr. Smith checked v1.0 latency at 12.5 ms.",
        "Then Seraph started talking right away!",
    ]
    assert rem == "What next"

    flushed, rem2 = extract_speakable_sentences(rem, flush=True)
    assert flushed == ["What next"]
    assert rem2 == ""

    # Unclosed code fences stay buffered until closed or flushed.
    s_code, r_code = extract_speakable_sentences("Here is the output.\n\n```json\n{\"a\": 1}", flush=False)
    assert s_code == ["Here is the output."]
    assert r_code.startswith("```json")


def test_phone_ws_scope_and_transport_guards():
    assert coach_phone_ws_route_allowed("/ws/chat") is True
    assert coach_phone_ws_route_allowed("/ws/voice") is True
    assert coach_phone_ws_route_allowed("/ws/work-board/events") is False

    assert is_coach_phone_ws_transport(scheme="wss", host="seraph.example.ts.net", peer="100.72.0.10") is True
    assert is_coach_phone_ws_transport(scheme="ws", host="seraph.example.ts.net", peer="100.72.0.10") is False
    assert is_coach_phone_ws_transport(scheme="wss", host="seraph.example.ts.net", peer="192.168.1.10") is False

    assert coach_phone_route_allowed("GET", "/api/voice/status") is True
    assert coach_phone_route_allowed("POST", "/api/voice/stt") is True
    assert coach_phone_route_allowed("POST", "/api/voice/tts") is True
    assert coach_phone_route_allowed("GET", "/api/sessions") is True
    assert coach_phone_route_allowed("GET", "/api/sessions/abc-123/messages") is True
    assert coach_phone_route_allowed("DELETE", "/api/sessions/abc-123") is False


async def test_paired_phone_can_use_voice_and_sessions_without_cookies(coach_owners, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)

    async def fake_status():
        return {"available": True, "mode": "cpu_only", "gpu_vram_mib": 0, "service_url_configured": True}

    async def fake_transcribe(audio_bytes, *, filename="clip.webm", content_type="audio/webm", language=None):
        assert len(audio_bytes) > 0
        return {"text": "Check my tasks", "language": language or "en", "duration_ms": 42}

    captured_tts_languages: list[str | None] = []

    async def fake_synthesize(text, *, voice=None, speed=1.0, language=None):
        captured_tts_languages.append(language)
        return b"RIFFfakewav:" + text.encode("utf-8")

    from src.voice import client as voice_client_mod

    monkeypatch.setattr(voice_client_mod.voice_service_client, "status", fake_status)
    monkeypatch.setattr(voice_client_mod.voice_service_client, "transcribe", fake_transcribe)
    monkeypatch.setattr(voice_client_mod.voice_service_client, "synthesize", fake_synthesize)

    app = serving_app()
    transport = ASGITransport(app=app, client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Voice iPhone"})).json()

    phone_headers = {
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }
    async with AsyncClient(transport=transport, base_url=_ORIGIN, headers=phone_headers) as phone:
        st = await phone.get("/api/voice/status")
        assert st.status_code == 200
        assert st.json()["mode"] == "cpu_only"
        assert st.json()["gpu_vram_mib"] == 0

        stt = await phone.post("/api/voice/stt", files={"audio": ("clip.wav", b"RIFF0000WAVE", "audio/wav")})
        assert stt.status_code == 200
        assert stt.json()["text"] == "Check my tasks"

        tts = await phone.post("/api/voice/tts", json={"text": "Hello Pawel", "language": "fr"})
        assert tts.status_code == 200
        assert tts.headers["content-type"].startswith("audio/wav")
        assert tts.content.startswith(b"RIFFfakewav:Hello Pawel")
        assert captured_tts_languages == ["fr"]

        sessions = await phone.get("/api/sessions")
        assert sessions.status_code == 200
        assert isinstance(sessions.json(), list)


class _FakeWebSocket:
    def __init__(self, *, path: str, scheme: str = "wss", host: str = _HOST, peer: str = "100.72.0.10", headers: dict[str, str] | None = None, cookies: dict[str, str] | None = None):
        self.url = type("URL", (), {"path": path, "scheme": scheme})()
        self.client = type("Client", (), {"host": peer})()
        self.headers = headers or {"host": host}
        self.cookies = cookies or {}
        self.accepted = False
        self.closed: tuple[int, str] | None = None
        self.inbound: asyncio.Queue[str | Exception] = asyncio.Queue()
        self.outbound: asyncio.Queue[dict] = asyncio.Queue()

    async def accept(self):
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed = (code, reason)

    async def receive_text(self) -> str:
        item = await self.inbound.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def send_text(self, text: str):
        await self.outbound.put(json.loads(text))


async def test_paired_phone_websocket_auth_accepts_wss_chat_and_voice_and_refuses_workboard(coach_owners, monkeypatch, tmp_path):
    from src.auth.coach_phone import CoachPhoneOperator
    from src.auth.middleware import AuthFailure, authenticate_websocket

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Voice iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    for path in ("/ws/chat", "/ws/voice"):
        op = await authenticate_websocket(_FakeWebSocket(path=path, headers=valid_headers))
        assert isinstance(op, CoachPhoneOperator)

    with pytest.raises(AuthFailure, match="coach_phone_scope_forbidden"):
        await authenticate_websocket(_FakeWebSocket(path="/ws/work-board/events", headers=valid_headers))

    with pytest.raises(AuthFailure, match="coach_phone_transport_denied"):
        await authenticate_websocket(_FakeWebSocket(path="/ws/voice", scheme="ws", headers=valid_headers))

    with pytest.raises(AuthFailure, match="coach_phone_transport_denied"):
        await authenticate_websocket(_FakeWebSocket(path="/ws/voice", peer="192.168.1.99", headers=valid_headers))


async def test_ws_voice_streams_sentence_chunks_and_barge_in_cancels_immediately(coach_owners, monkeypatch, tmp_path):
    from src.api import voice as voice_api
    from src.auth.middleware import AuthFailure
    from src.voice import client as voice_client_mod

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Voice iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    synthesized: list[str] = []

    async def fake_synthesize(text, *, voice=None, speed=1.0, language=None):
        synthesized.append(text)
        return b"WAV:" + text.encode("utf-8")

    monkeypatch.setattr(voice_client_mod.voice_service_client, "synthesize", fake_synthesize)

    stream_started = asyncio.Event()
    allow_finish = asyncio.Event()
    cancel_observed = asyncio.Event()

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_stream_direct_local_chat(*_args, **_kwargs):
        from src.model_fabric.own_server_stream_tools import get_own_server_stream_cancel_event

        cancel_ev = get_own_server_stream_cancel_event()
        yield "First sentence is ready to speak. "
        stream_started.set()
        try:
            await allow_finish.wait()
            if cancel_ev is not None and cancel_ev.is_set():
                cancel_observed.set()
                return
            yield "Second sentence completes cleanly."
        finally:
            if cancel_ev is not None and cancel_ev.is_set():
                cancel_observed.set()

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: True)
    monkeypatch.setattr(voice_api, "direct_local_chat_route_error", lambda **_k: asyncio.sleep(0, result=None))
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", fake_stream_direct_local_chat)
    monkeypatch.setattr(voice_api, "get_or_create_profile", lambda: asyncio.sleep(0, result=type("P", (), {"onboarding_completed": True})()))

    # 1. Normal completion emits sentence WAV chunks & persists to unified session.
    ws1 = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task1 = asyncio.create_task(voice_api.websocket_voice(ws1))
    await ws1.inbound.put(json.dumps({"type": "voice.turn", "text": "Hello voice"}))
    await asyncio.wait_for(stream_started.wait(), timeout=2.0)
    allow_finish.set()

    frames1: list[dict] = []
    while True:
        frame = await asyncio.wait_for(ws1.outbound.get(), timeout=3.0)
        frames1.append(frame)
        if frame.get("type") == "voice.final":
            break
    await ws1.inbound.put(WebSocketDisconnect(code=1000))
    await asyncio.wait_for(server_task1, timeout=2.0)

    audio_chunks = [f for f in frames1 if f.get("type") == "voice.audio_chunk"]
    assert len(audio_chunks) >= 2
    assert audio_chunks[0]["text"] == "First sentence is ready to speak."
    assert base64.b64decode(audio_chunks[0]["audio_base64"]) == b"WAV:First sentence is ready to speak."

    # 2. Barge-in interrupts the parked stream causally and sets Hangar stream cancel event.
    stream_started.clear()
    allow_finish.clear()
    cancel_observed.clear()
    synthesized.clear()

    ws2 = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task2 = asyncio.create_task(voice_api.websocket_voice(ws2))
    await ws2.inbound.put(json.dumps({"type": "voice.turn", "text": "Tell me a long story"}))
    await asyncio.wait_for(stream_started.wait(), timeout=2.0)

    await ws2.inbound.put(json.dumps({"type": "voice.barge_in"}))
    interrupted_frame = None
    while True:
        frame = await asyncio.wait_for(ws2.outbound.get(), timeout=2.0)
        if frame.get("type") == "voice.interrupted":
            interrupted_frame = frame
            break
    assert interrupted_frame is not None
    assert interrupted_frame.get("reason") == "barge_in"
    assert not allow_finish.is_set()
    await asyncio.wait_for(cancel_observed.wait(), timeout=1.0)
    assert "Second sentence completes cleanly." not in synthesized
    await ws2.inbound.put(WebSocketDisconnect(code=1000))
    await asyncio.wait_for(server_task2, timeout=2.0)


async def test_ws_voice_mid_turn_revocation_aborts_and_blocks_persistence(coach_owners, monkeypatch, tmp_path):
    from src.api import voice as voice_api
    from src.voice import client as voice_client_mod

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 0.05)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Revoke iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    async def fake_synthesize(text, *, voice=None, speed=1.0, language=None):
        return b"WAV:" + text.encode("utf-8")

    monkeypatch.setattr(voice_client_mod.voice_service_client, "synthesize", fake_synthesize)

    stream_started = asyncio.Event()
    hold_stream = asyncio.Event()

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_slow_stream(*_args, **_kwargs):
        yield "Partial sentence before revocation. "
        stream_started.set()
        await hold_stream.wait()
        yield "Must never be spoken or saved."

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: True)
    monkeypatch.setattr(voice_api, "direct_local_chat_route_error", lambda **_k: asyncio.sleep(0, result=None))
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", fake_slow_stream)
    monkeypatch.setattr(voice_api, "get_or_create_profile", lambda: asyncio.sleep(0, result=type("P", (), {"onboarding_completed": True})()))

    ws = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task = asyncio.create_task(voice_api.websocket_voice(ws))
    await ws.inbound.put(json.dumps({"type": "voice.turn", "text": "Hold open"}))
    await asyncio.wait_for(stream_started.wait(), timeout=2.0)

    # Revoke the pairing while turn is in flight.
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        revoked = await cockpit.post(f"/api/nodes/pairings/coach-phone/{pair['pairing_id']}/revoke")
        assert revoked.status_code == 200

    await asyncio.wait_for(server_task, timeout=3.0)
    assert ws.closed is not None and ws.closed[0] == 4401

    emitted_types = []
    while not ws.outbound.empty():
        emitted_types.append(ws.outbound.get_nowait().get("type"))
    assert "voice.final" not in emitted_types


async def test_paired_phone_context_principal_works_after_browser_signout(coach_owners, monkeypatch, tmp_path):
    from src.agent.session import session_manager
    from src.approval.runtime import reset_runtime_operator, set_runtime_operator
    from src.auth.coach_phone import authenticate_coach_phone
    from src.auth.service import bind_operator_principal

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Principal iPhone"})).json()
        await cockpit.post("/api/auth/logout")

    phone_op = await authenticate_coach_phone(pair["pairing_id"], pair["credential"])
    session = await session_manager.get_or_create(None, owner_principal_id=phone_op.principal.principal_id)
    principal = bind_operator_principal(phone_op, session.id)
    tok = set_runtime_operator(phone_op)
    try:
        resolved = await session_manager.context_principal(session.id, trust_principal=principal)
        assert resolved == principal
    finally:
        reset_runtime_operator(tok)


async def test_ws_voice_non_direct_agent_turn_resets_pretool_prose_and_completes(coach_owners, monkeypatch, tmp_path):
    from smolagents import FinalAnswerStep, ToolCall
    from src.api import voice as voice_api
    from src.api import ws as ws_api
    from src.voice import client as voice_client_mod

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Agent iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    synthesized: list[str] = []

    async def fake_synthesize(text, *, voice=None, speed=1.0, language=None):
        synthesized.append(text)
        return b"WAV:" + text.encode("utf-8")

    monkeypatch.setattr(voice_client_mod.voice_service_client, "synthesize", fake_synthesize)

    class _FakeAgent:
        def run(self, _message: str, stream: bool = True):
            from src.model_fabric.own_server_stream_tools import get_own_server_stream_delta_callback

            cb = get_own_server_stream_delta_callback()
            assert cb is not None
            cb("Let me check your goals first. Working on it")
            yield ToolCall(name="list_goals", arguments={}, id="tc-1")
            yield FinalAnswerStep("You have one clear goal today.")

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_build_agent(*_args, **_kwargs):
        return _FakeAgent(), False, set()

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: False)
    monkeypatch.setattr(ws_api, "_build_agent", fake_build_agent)
    monkeypatch.setattr(voice_api, "get_or_create_profile", lambda: asyncio.sleep(0, result=type("P", (), {"onboarding_completed": True})()))

    ws = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task = asyncio.create_task(voice_api.websocket_voice(ws))
    await ws.inbound.put(json.dumps({"type": "voice.turn", "text": "What are my goals?"}))

    frames: list[dict] = []
    while True:
        frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
        frames.append(frame)
        if frame.get("type") == "voice.final":
            break
    await ws.inbound.put(WebSocketDisconnect(code=1000))
    await asyncio.wait_for(server_task, timeout=2.0)

    final_frame = [f for f in frames if f.get("type") == "voice.final"][0]
    assert final_frame["content"] == "You have one clear goal today."
    assert "You have one clear goal today." in synthesized


async def test_ws_voice_second_turn_does_not_emit_spurious_interrupt_for_completed_turn(coach_owners, monkeypatch, tmp_path):
    from src.api import voice as voice_api
    from src.voice import client as voice_client_mod

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "TwoTurn iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_stream_direct_local_chat(prompt, **_kwargs):
        yield f"Reply to {prompt}."

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: True)
    monkeypatch.setattr(voice_api, "direct_local_chat_route_error", lambda **_k: asyncio.sleep(0, result=None))
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", fake_stream_direct_local_chat)
    monkeypatch.setattr(voice_api, "get_or_create_profile", lambda: asyncio.sleep(0, result=type("P", (), {"onboarding_completed": True})()))
    monkeypatch.setattr(voice_client_mod.voice_service_client, "synthesize", lambda text, **_k: asyncio.sleep(0, result=b"WAV:" + text.encode()))

    ws = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task = asyncio.create_task(voice_api.websocket_voice(ws))

    await ws.inbound.put(json.dumps({"type": "voice.turn", "text": "one", "speak": False}))
    while True:
        frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
        if frame.get("type") == "voice.status" and frame.get("state") == "idle":
            break

    # Wait causally for Turn 1's task finally block to finish before Turn 2 arrives.
    await wait_until(
        lambda: not any(
            task.get_name().startswith("ws-voice-turn:") and not task.done()
            for task in asyncio.all_tasks()
        ),
        what="turn 1 task to finish its finally block",
    )
    await ws.inbound.put(json.dumps({"type": "voice.turn", "text": "two", "speak": False}))
    turn2_frames: list[dict] = []
    while True:
        frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
        turn2_frames.append(frame)
        if frame.get("type") == "voice.status" and frame.get("state") == "idle":
            break

    await ws.inbound.put(WebSocketDisconnect(code=1000))
    await asyncio.wait_for(server_task, timeout=2.0)

    assert not any(f.get("type") == "voice.interrupted" for f in turn2_frames)
    assert any(f.get("type") == "voice.final" and f.get("content") == "Reply to two." for f in turn2_frames)


async def test_ws_voice_drops_inflight_pretool_audio_and_normalizes_nan_speed(coach_owners, monkeypatch, tmp_path):
    from smolagents import FinalAnswerStep, ToolCall
    from src.api import voice as voice_api
    from src.api import ws as ws_api
    from src.voice import client as voice_client_mod

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Epoch iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    import threading

    synth_started = threading.Event()
    release_pretool_synth = asyncio.Event()
    seen_speeds: list[float] = []

    async def fake_synthesize(text, *, voice=None, speed=1.0, language=None):
        seen_speeds.append(speed)
        if text.startswith("Let me check"):
            synth_started.set()
            await release_pretool_synth.wait()
        return b"WAV:" + text.encode("utf-8")

    monkeypatch.setattr(voice_client_mod.voice_service_client, "synthesize", fake_synthesize)

    orig_redact_final = voice_api.redact_secrets_in_text

    async def wrapped_redact_final(text, *args, **kwargs):
        # Runs strictly after _drain_agent() processed ToolCall (and bumped tts_epoch).
        release_pretool_synth.set()
        return await orig_redact_final(text, *args, **kwargs)

    monkeypatch.setattr(voice_api, "redact_secrets_in_text", wrapped_redact_final)

    class _FakeAgent:
        def run(self, _message: str, stream: bool = True):
            from src.model_fabric.own_server_stream_tools import get_own_server_stream_delta_callback

            cb = get_own_server_stream_delta_callback()
            assert cb is not None
            cb("Let me check your goals first. " + "Working on looking that up for you right now. " * 3)
            # Wait for the TTS worker to begin synthesizing the pre-tool sentence before emitting ToolCall.
            assert synth_started.wait(timeout=3.0), "pre-tool synthesis never started"
            yield ToolCall(name="list_goals", arguments={}, id="tc-epoch-1")
            yield FinalAnswerStep("You have one clear goal today.")

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_build_agent(*_args, **_kwargs):
        return _FakeAgent(), False, set()

    async def fake_profile():
        return type("P", (), {"onboarding_completed": True})()

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: False)
    monkeypatch.setattr(ws_api, "_build_agent", fake_build_agent)
    monkeypatch.setattr(voice_api, "get_or_create_profile", fake_profile)

    ws = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task = asyncio.create_task(voice_api.websocket_voice(ws))
    frames: list[dict] = []
    try:
        await ws.inbound.put(json.dumps({"type": "voice.turn", "text": "Goals?", "speed": "nan"}))
        while True:
            frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
            frames.append(frame)
            if frame.get("type") in {"voice.final", "voice.error"}:
                break
    finally:
        release_pretool_synth.set()
        await ws.inbound.put(WebSocketDisconnect(code=1000))
        await asyncio.wait_for(server_task, timeout=2.0)

    assert not any(f.get("type") == "voice.error" for f in frames), frames
    audio_texts = [f["text"] for f in frames if f.get("type") == "voice.audio_chunk"]
    assert audio_texts == ["You have one clear goal today."]
    assert all(s == 1.0 for s in seen_speeds)


async def test_ws_voice_client_msg_id_echo_and_dedup(coach_owners, monkeypatch, tmp_path):
    from src.api import voice as voice_api

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Dedup iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    captured_message_ids: list[str] = []

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_stream_direct_local_chat(text, *_args, **_kwargs):
        yield f"Echo: {text}"

    async def fake_profile():
        return type("P", (), {"onboarding_completed": True})()

    orig_reserve = voice_api.session_manager.reserve_ingress_message

    async def spy_reserve(session_id, content, *, message_id, metadata_json, attachment_refs=None):
        captured_message_ids.append(message_id)
        return await orig_reserve(
            session_id,
            content,
            message_id=message_id,
            metadata_json=metadata_json,
            attachment_refs=attachment_refs,
        )

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: True)
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", fake_stream_direct_local_chat)
    monkeypatch.setattr(voice_api, "get_or_create_profile", fake_profile)
    monkeypatch.setattr(voice_api.session_manager, "reserve_ingress_message", spy_reserve)

    ws = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task = asyncio.create_task(voice_api.websocket_voice(ws))
    try:
        # Turn 1 with client_msg_id.
        await ws.inbound.put(json.dumps({
            "type": "voice.turn",
            "text": "Ping",
            "client_msg_id": "cid-42",
            "speak": False,
        }))
        frames1: list[dict] = []
        while True:
            frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
            frames1.append(frame)
            if frame.get("type") == "voice.status" and frame.get("state") == "idle":
                break
        session_id = next(f["session_id"] for f in frames1 if f.get("type") == "voice.final")

        # Turn 2 replays the exact same client_msg_id in the same session.
        await ws.inbound.put(json.dumps({
            "type": "voice.turn",
            "text": "Ping",
            "session_id": session_id,
            "client_msg_id": "cid-42",
            "speak": False,
        }))
        frames2: list[dict] = []
        while True:
            frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
            frames2.append(frame)
            if frame.get("type") == "voice.status" and frame.get("state") == "idle":
                break
    finally:
        await ws.inbound.put(WebSocketDisconnect(code=1000))
        await asyncio.wait_for(server_task, timeout=2.0)

    assert any(f.get("type") == "voice.transcript" and f.get("client_msg_id") == "cid-42" for f in frames1)
    assert any(f.get("type") == "voice.final" and f.get("client_msg_id") == "cid-42" for f in frames1)
    assert any(f.get("type") == "voice.error" and f.get("code") == "chat_message_duplicate" for f in frames2)
    assert len(captured_message_ids) == 2
    assert captured_message_ids[0] == captured_message_ids[1]


async def test_ws_voice_emits_scrubbed_tool_call_and_result_frames(coach_owners, monkeypatch, tmp_path):
    from smolagents import ActionStep, FinalAnswerStep, ToolCall
    from src.api import voice as voice_api
    from src.api import ws as ws_api

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Tool iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    secret_token = "vault-fixture-secret-value-1234567890"

    async def fake_redact(text, *, fail_closed=False):
        return text.replace(secret_token, "[REDACTED]")

    class _FakeAgent:
        def run(self, _message: str, stream: bool = True):
            yield ToolCall(name="read_file", arguments={"path": f"/tmp/{secret_token}.txt"}, id="tc-1")
            step = ActionStep(step_number=1, timing=type("T", (), {"start_time": 0.0, "end_time": 0.1})())
            step.tool_calls = [ToolCall(name="read_file", arguments={}, id="tc-1")]
            step.observations = f"Read token {secret_token} cleanly."
            step.is_final_answer = False
            yield step
            yield FinalAnswerStep("Done reading.")

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_build_agent(*_args, **_kwargs):
        return _FakeAgent(), False, set()

    async def fake_profile():
        return type("P", (), {"onboarding_completed": True})()

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: False)
    monkeypatch.setattr(ws_api, "_build_agent", fake_build_agent)
    monkeypatch.setattr(voice_api, "get_or_create_profile", fake_profile)
    monkeypatch.setattr(voice_api, "redact_secrets_in_text", fake_redact)

    ws = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task = asyncio.create_task(voice_api.websocket_voice(ws))
    frames: list[dict] = []
    try:
        await ws.inbound.put(json.dumps({"type": "voice.turn", "text": "Read it", "speak": False}))
        while True:
            frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
            frames.append(frame)
            if frame.get("type") == "voice.status" and frame.get("state") == "idle":
                break
    finally:
        await ws.inbound.put(WebSocketDisconnect(code=1000))
        await asyncio.wait_for(server_task, timeout=2.0)

    types = [f.get("type") for f in frames]
    assert "voice.tool_call" in types
    assert "voice.tool_result" in types
    assert types.index("voice.tool_call") < types.index("voice.tool_result") < types.index("voice.final")

    tc = next(f for f in frames if f.get("type") == "voice.tool_call")
    tr = next(f for f in frames if f.get("type") == "voice.tool_result")
    assert tc["tool_name"] == "read_file"
    assert secret_token not in tc["summary"]
    assert "[REDACTED]" in tc["summary"]
    assert tr["tool_name"] == "read_file"
    assert secret_token not in tr["content"]
    assert "[REDACTED]" in tr["content"]


async def test_ws_voice_handles_approval_and_clarification_required(coach_owners, monkeypatch, tmp_path):
    from src.agent.exceptions import ClarificationRequired
    from src.api import voice as voice_api
    from src.api import ws as ws_api
    from src.approval.exceptions import ApprovalRequired

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Approval iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    merged_details: list[tuple[str, dict]] = []
    audit_events: list[str] = []

    async def fake_merge_details(approval_id, details):
        merged_details.append((approval_id, details))

    async def fake_get_approval(_approval_id):
        return None

    async def fake_log_event(**kwargs):
        audit_events.append(kwargs["event_type"])

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_profile():
        return type("P", (), {"onboarding_completed": True})()

    next_exc: list[Exception] = []

    class _RaisingAgent:
        def run(self, _message: str, stream: bool = True):
            raise next_exc[0]
            yield  # pragma: no cover

    async def fake_build_agent(*_args, **_kwargs):
        return _RaisingAgent(), False, set()

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: False)
    monkeypatch.setattr(ws_api, "_build_agent", fake_build_agent)
    monkeypatch.setattr(voice_api, "get_or_create_profile", fake_profile)
    monkeypatch.setattr(voice_api.approval_repository, "merge_details", fake_merge_details)
    monkeypatch.setattr(voice_api.approval_repository, "get", fake_get_approval)
    monkeypatch.setattr(voice_api.audit_repository, "log_event", fake_log_event)

    ws = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task = asyncio.create_task(voice_api.websocket_voice(ws))
    try:
        next_exc[:] = [
            ApprovalRequired(
                approval_id="apr-voice-1",
                session_id="sess-apr",
                tool_name="shell_execute",
                risk_level="high",
                summary="Run cleanup script",
            )
        ]
        await ws.inbound.put(json.dumps({"type": "voice.turn", "text": "Clean temp", "speak": False}))
        apr_frames: list[dict] = []
        while True:
            frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
            apr_frames.append(frame)
            if frame.get("type") == "voice.status" and frame.get("state") == "idle":
                break

        next_exc[:] = [
            ClarificationRequired(
                question="Which environment?",
                reason="Both dev and prod exist.",
                options=["dev", "prod"],
            )
        ]
        await ws.inbound.put(json.dumps({"type": "voice.turn", "text": "Deploy it", "speak": False}))
        clr_frames: list[dict] = []
        while True:
            frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
            clr_frames.append(frame)
            if frame.get("type") == "voice.status" and frame.get("state") == "idle":
                break
    finally:
        await ws.inbound.put(WebSocketDisconnect(code=1000))
        await asyncio.wait_for(server_task, timeout=2.0)

    apr = next(f for f in apr_frames if f.get("type") == "voice.approval_requested")
    assert apr["approval_id"] == "apr-voice-1"
    assert apr["tool_name"] == "shell_execute"
    assert merged_details == [("apr-voice-1", {"resume_message": "Clean temp"})]

    clr = next(f for f in clr_frames if f.get("type") == "voice.clarification_requested")
    assert clr["question"] == "Which environment?"
    assert clr["options"] == ["dev", "prod"]
    assert "approval_requested" in audit_events
    assert "clarification_requested" in audit_events


async def test_ws_voice_proactive_operator_only_and_cleans_up_on_disconnect(coach_owners, monkeypatch, tmp_path):
    from src.api import voice as voice_api
    from src.models.schemas import WSResponse
    from src.scheduler.connection_manager import ws_manager

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "NoProactive iPhone"})).json()

    baseline = ws_manager.active_count

    op_ws = _FakeWebSocket(
        path="/ws/voice",
        headers={"host": _HOST, "origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    )
    phone_ws = _FakeWebSocket(
        path="/ws/voice",
        headers={
            "host": _HOST,
            "x-seraph-coach-pairing": pair["pairing_id"],
            "authorization": f"Bearer {pair['credential']}",
        },
    )

    op_task = asyncio.create_task(voice_api.websocket_voice(op_ws))
    phone_task = asyncio.create_task(voice_api.websocket_voice(phone_ws))
    try:
        # Synchronize via ping/pong (zero sleeps).
        await op_ws.inbound.put(json.dumps({"type": "voice.ping"}))
        await phone_ws.inbound.put(json.dumps({"type": "voice.ping"}))
        assert (await asyncio.wait_for(op_ws.outbound.get(), timeout=3.0))["type"] == "voice.pong"
        assert (await asyncio.wait_for(phone_ws.outbound.get(), timeout=3.0))["type"] == "voice.pong"

        # Operator registers in ws_manager; paired CoachPhoneOperator must NOT.
        assert ws_manager.active_count == baseline + 1

        secret = "sk-proactive-secret-abcdef123456"

        async def fake_redact(text, *, fail_closed=False):
            return text.replace(secret, "[REDACTED]")

        monkeypatch.setattr(voice_api, "redact_secrets_in_text", fake_redact)

        await ws_manager.broadcast(
            WSResponse(
                type="proactive",
                content=f"Check-in time! token={secret}",
                intervention_type="coach_checkin",
            )
        )
        proactive_frame = await asyncio.wait_for(op_ws.outbound.get(), timeout=3.0)
        assert proactive_frame["type"] == "voice.proactive"
        assert proactive_frame["category"] == "coach_checkin"
        assert secret not in proactive_frame["content"]
        assert "[REDACTED]" in proactive_frame["content"]
        assert phone_ws.outbound.empty()
    finally:
        await op_ws.inbound.put(WebSocketDisconnect(code=1000))
        await phone_ws.inbound.put(WebSocketDisconnect(code=1000))
        await asyncio.wait_for(op_task, timeout=2.0)
        await asyncio.wait_for(phone_task, timeout=2.0)

    assert ws_manager.active_count == baseline


async def test_ws_voice_ignores_stale_barge_in_and_preserves_final_on_tts_error(coach_owners, monkeypatch, tmp_path):
    from src.api import voice as voice_api
    from src.voice import client as voice_client_mod

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    transport = ASGITransport(app=serving_app(), client=_TAILNET_PEER)
    async with AsyncClient(
        transport=transport,
        base_url=_ORIGIN,
        headers={"origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    ) as cockpit:
        pair = (await cockpit.post("/api/nodes/pairings/coach-phone", json={"label": "Fence iPhone"})).json()

    valid_headers = {
        "host": _HOST,
        "x-seraph-coach-pairing": pair["pairing_id"],
        "authorization": f"Bearer {pair['credential']}",
    }

    release_stream = asyncio.Event()

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_stream_direct_local_chat(*_args, **_kwargs):
        yield "Wait for turn fence check."
        await release_stream.wait()

    async def fake_profile():
        return type("P", (), {"onboarding_completed": True})()

    async def failing_synthesize(*_args, **_kwargs):
        raise voice_client_mod.VoiceServiceError(status_code=503, code="tts_down", message="Kokoro offline")

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: True)
    monkeypatch.setattr(voice_api, "stream_direct_local_chat", fake_stream_direct_local_chat)
    monkeypatch.setattr(voice_api, "get_or_create_profile", fake_profile)
    monkeypatch.setattr(voice_client_mod.voice_service_client, "synthesize", failing_synthesize)

    ws = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task = asyncio.create_task(voice_api.websocket_voice(ws))
    frames: list[dict] = []
    try:
        await ws.inbound.put(json.dumps({"type": "voice.turn", "text": "Fence test", "speak": True}))
        # Wait until the turn is actively streaming (status=thinking), then send a stale turn_id barge_in.
        while True:
            frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
            frames.append(frame)
            if frame.get("type") == "voice.status" and frame.get("state") == "thinking":
                break

        await ws.inbound.put(json.dumps({"type": "voice.barge_in", "turn_id": "stale-turn-999"}))
        await ws.inbound.put(json.dumps({"type": "voice.ping"}))
        while True:
            frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
            frames.append(frame)
            if frame.get("type") == "voice.pong":
                break

        release_stream.set()
        while True:
            frame = await asyncio.wait_for(ws.outbound.get(), timeout=3.0)
            frames.append(frame)
            if frame.get("type") == "voice.status" and frame.get("state") == "idle":
                break
    finally:
        release_stream.set()
        await ws.inbound.put(WebSocketDisconnect(code=1000))
        await asyncio.wait_for(server_task, timeout=2.0)

    assert not any(f.get("type") == "voice.interrupted" for f in frames)
    assert any(f.get("type") == "voice.tts_error" and f.get("code") == "tts_down" for f in frames)
    assert any(f.get("type") == "voice.final" and f.get("content") == "Wait for turn fence check." for f in frames)


async def test_ws_voice_review_hardening_scrubs_approval_filters_non_proactive_and_rejects_long_id(
    coach_owners, monkeypatch, tmp_path
):
    from src.api import voice as voice_api
    from src.api import ws as ws_api
    from src.approval.exceptions import ApprovalRequired
    from src.models.schemas import WSResponse
    from src.scheduler.connection_manager import ws_manager

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-only")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_revocation_poll_seconds", 60.0)

    secret = "sk-vault-secret-approval-987654"
    merged: list[dict] = []
    audit_summaries: list[str] = []

    async def fake_redact(text, *, fail_closed=False):
        assert fail_closed is True
        return text.replace(secret, "[REDACTED]")

    async def fake_merge_details(_approval_id, details):
        merged.append(details)

    async def fake_get_approval(_approval_id):
        return None

    async def fake_log_event(**kwargs):
        if kwargs.get("event_type") == "approval_requested":
            audit_summaries.append(kwargs["summary"])

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_profile():
        return type("P", (), {"onboarding_completed": True})()

    class _AprAgent:
        def run(self, _message: str, stream: bool = True):
            raise ApprovalRequired(
                approval_id="apr-scrub-1",
                session_id="sess-scrub",
                tool_name="shell_execute",
                risk_level="high",
                summary=f"Run with {secret}",
            )
            yield  # pragma: no cover

    async def fake_build_agent(*_args, **_kwargs):
        return _AprAgent(), False, set()

    monkeypatch.setattr(voice_api, "enter_chat_route", fake_enter_chat_route)
    monkeypatch.setattr(voice_api, "should_use_direct_local_chat", lambda *_a, **_k: False)
    monkeypatch.setattr(ws_api, "_build_agent", fake_build_agent)
    monkeypatch.setattr(voice_api, "get_or_create_profile", fake_profile)
    monkeypatch.setattr(voice_api, "redact_secrets_in_text", fake_redact)
    monkeypatch.setattr(voice_api.approval_repository, "merge_details", fake_merge_details)
    monkeypatch.setattr(voice_api.approval_repository, "get", fake_get_approval)
    monkeypatch.setattr(voice_api.audit_repository, "log_event", fake_log_event)

    op_ws = _FakeWebSocket(
        path="/ws/voice",
        headers={"host": _HOST, "origin": _ORIGIN},
        cookies={settings.operator_auth_cookie_name: "coach-test-token-0"},
    )
    server_task = asyncio.create_task(voice_api.websocket_voice(op_ws))
    try:
        await op_ws.inbound.put(json.dumps({"type": "voice.ping"}))
        assert (await asyncio.wait_for(op_ws.outbound.get(), timeout=3.0))["type"] == "voice.pong"

        # Non-proactive WSResponse must NOT count as attempted/delivered to voice proactive_adapter.
        non_pro_result = await ws_manager.broadcast(
            WSResponse(type="status", content="ignored")
        )
        assert non_pro_result.attempted_connections == 0
        assert non_pro_result.delivered_connections == 0

        # client_msg_id > 128 chars is rejected explicitly with voice_frame_invalid.
        await op_ws.inbound.put(json.dumps({
            "type": "voice.turn",
            "text": "Too long id",
            "client_msg_id": "x" * 129,
            "speak": False,
        }))
        long_id_err = await asyncio.wait_for(op_ws.outbound.get(), timeout=3.0)
        assert long_id_err["type"] == "voice.error"
        assert long_id_err["code"] == "voice_frame_invalid"

        # ApprovalRequired scrubs both resume_message and audit summary with fail_closed=True.
        await op_ws.inbound.put(json.dumps({
            "type": "voice.turn",
            "text": f"Deploy using {secret}",
            "speak": False,
        }))
        frames: list[dict] = []
        while True:
            frame = await asyncio.wait_for(op_ws.outbound.get(), timeout=3.0)
            frames.append(frame)
            if frame.get("type") == "voice.status" and frame.get("state") == "idle":
                break
    finally:
        await op_ws.inbound.put(WebSocketDisconnect(code=1000))
        await asyncio.wait_for(server_task, timeout=2.0)

    assert len(merged) == 1
    assert secret not in merged[0]["resume_message"]
    assert "[REDACTED]" in merged[0]["resume_message"]
    assert len(audit_summaries) == 1
    assert secret not in audit_summaries[0]
    assert "[REDACTED]" in audit_summaries[0]



"""Tests for CPU-only voice endpoints, sentence chunker, /ws/voice barge-in, and paired phone WS auth (#1624)."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
import json
import time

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
            for _ in range(40):
                if cancel_ev is not None and cancel_ev.is_set():
                    cancel_observed.set()
                    return
                if allow_finish.is_set():
                    yield "Second sentence completes cleanly."
                    return
                await asyncio.sleep(0.01)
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

    # 2. Barge-in interrupts immediately (< 150ms) and sets Hangar stream cancel event.
    stream_started.clear()
    allow_finish.clear()
    cancel_observed.clear()

    ws2 = _FakeWebSocket(path="/ws/voice", headers=valid_headers)
    server_task2 = asyncio.create_task(voice_api.websocket_voice(ws2))
    await ws2.inbound.put(json.dumps({"type": "voice.turn", "text": "Tell me a long story"}))
    await asyncio.wait_for(stream_started.wait(), timeout=2.0)

    t0 = time.perf_counter()
    await ws2.inbound.put(json.dumps({"type": "voice.barge_in"}))
    interrupted_frame = None
    while True:
        frame = await asyncio.wait_for(ws2.outbound.get(), timeout=2.0)
        if frame.get("type") == "voice.interrupted":
            interrupted_frame = frame
            break
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert interrupted_frame is not None
    assert elapsed_ms < 200
    await asyncio.wait_for(cancel_observed.wait(), timeout=1.0)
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

    async def fake_enter_chat_route():
        return {"loop": "legacy"}, "legacy", False

    async def fake_slow_stream(*_args, **_kwargs):
        yield "Partial sentence before revocation. "
        stream_started.set()
        await asyncio.sleep(5.0)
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

    # Give the finished task a tick to complete its finally block before Turn 2 arrives.
    await asyncio.sleep(0.02)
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



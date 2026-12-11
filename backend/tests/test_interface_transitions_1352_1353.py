"""#1352 and #1353 (follow-ups to #1208): interface owner transitions are complete.

#1352: when the WebSocket interface domain stops being served, every open
socket in it is closed with 1013 and the typed ``interface_blocked`` reason, at
its next receive (an idle socket at once, a socket running a turn after the
turn's final frame).

#1353: a live owner transition of an interface domain closes admission (typed
503 ``interface_owner_draining``), waits for every request and socket admitted
before it, and only then moves the row. The wait ends on real signals only:
the last admitted request ending, the operator's request going away, or
shutdown; the last two abort before the flip.

Every wait here is on a cause (an event the code under test sets); there are
no sleeps, retries or timers.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from sqlalchemy import update

from src.db.models import RuntimeCompositionState
from src.runtime_plugins import interfaces
from src.runtime_plugins.interfaces import (DRAIN_ABORTED_REASON, DRAIN_SHUTDOWN_REASON, DRAINING_REASON,
                                            InterfaceDomainMiddleware, InterfaceGate, interface_gate)
from src.runtime_plugins.ownership import (HTTP_DOMAIN, INTERFACE_DOMAINS, SETTINGS_DOMAIN, WEBSOCKET_DOMAIN,
                                           CompositionBindingError)

BLOCKED_CLOSE = {"type": "websocket.close", "code": 1013, "reason": "interface_blocked"}


async def _seed():
    from src.db.engine import init_db
    await init_db()


async def _set_row(domain, **values):
    from src.db.engine import get_session
    async with get_session() as session:
        await session.execute(update(RuntimeCompositionState).where(
            RuntimeCompositionState.runtime_domain == domain).values(**values))


async def _attached_gate(host=None) -> InterfaceGate:
    from src.runtime_plugins.bridge import cordis_host
    gate = InterfaceGate()
    await gate.attach(host or cordis_host, bundles=None, audit=False)
    return gate


def _observe_drain(gate: InterfaceGate) -> asyncio.Event:
    """An event set when ``gate`` starts waiting for its admitted work (the drain's own step)."""
    waiting = asyncio.Event()
    original = gate._wait_drained

    async def observed(*args, **kwargs):
        waiting.set()
        return await original(*args, **kwargs)
    gate._wait_drained = observed
    return waiting


class Peer:
    """The server side of one raw ASGI connection: what the client sends and what the app sent."""

    def __init__(self, first: dict) -> None:
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.inbox.put_nowait(first)
        self.sent: list[dict] = []
        self.closed = asyncio.Event()
        self.client_gone = False  # the client vanished: a close frame fails like uvicorn's

    async def receive(self):
        return await self.inbox.get()

    async def send(self, message):
        if self.client_gone and message.get("type") == "websocket.close":
            raise OSError("client disconnected")  # uvicorn's ClientDisconnected is an OSError
        self.sent.append(message)
        if message.get("type") == "websocket.close":
            self.closed.set()


class TurnEndpoint:
    """A WebSocket endpoint shaped like ``/ws/chat``: one turn per client message, run inline."""

    def __init__(self) -> None:
        self.accepted = asyncio.Event()
        self.turn_started = asyncio.Event()
        self.turn_release = asyncio.Event()
        self.disconnects: list[dict] = []
        self.turns: list[str] = []

    async def __call__(self, scope, receive, send):
        assert (await receive())["type"] == "websocket.connect"
        await send({"type": "websocket.accept"})
        self.accepted.set()
        while True:
            message = await receive()
            if message["type"] == "websocket.disconnect":
                self.disconnects.append(message)
                return
            self.turns.append(message["text"])
            self.turn_started.set()
            await self.turn_release.wait()
            await send({"type": "websocket.send", "text": f"final:{message['text']}"})


def _ws_scope(path="/ws/chat"):
    return {"type": "websocket", "path": path, "headers": []}


def _connect(gate, app, path="/ws/chat"):
    peer = Peer({"type": "websocket.connect"})
    task = asyncio.ensure_future(InterfaceDomainMiddleware(app, gate)(_ws_scope(path), peer.receive, peer.send))
    return peer, task


# ------------------------------------------------------------------ #1352 through the real lifespan

def _frames_until_close(socket):
    """Every frame the server sends until it closes the socket, and the close (code, reason)."""
    from starlette.websockets import WebSocketDisconnect
    frames = []
    with pytest.raises(WebSocketDisconnect) as closed:
        while True:
            frames.append(socket.receive_text())
    return frames, (closed.value.code, closed.value.reason)


def test_open_sockets_close_1013_when_the_websocket_domain_leaves_ready_through_the_real_lifespan():
    """The lifespan attaches the gate; a refresh that blocks the WebSocket domain closes open sockets."""
    from src.runtime_plugins.ownership import seed_legacy_inventory_sync
    from src.scheduler.connection_manager import ws_manager
    from tests.test_websocket import _close_sync_client_with_db, _make_sync_client_with_db
    client, patches, stack = _make_sync_client_with_db()
    try:
        assert interface_gate.attached, "the real lifespan attached the interface gate"

        async def seed():
            from src.db import engine as db_engine
            async with db_engine.engine.begin() as connection:
                await connection.run_sync(seed_legacy_inventory_sync)
            return await interface_gate.refresh()
        assert {item["state"] for item in client.portal.call(seed)} == {"active"}

        async def block_websocket():
            await _set_row(WEBSOCKET_DOMAIN, state="blocked", epoch=2)
            return await interface_gate.refresh()

        def admitted():
            entry = interface_gate.admitted.get(WEBSOCKET_DOMAIN)
            return (0, 0) if entry is None else (entry.count, len(entry.sockets))

        with client.websocket_connect("/ws/chat") as chat, client.websocket_connect("/ws/work-board/events") as board:
            assert json.loads(chat.receive_text())["type"] == "proactive"  # the welcome
            chat.send_text(json.dumps({"type": "ping"}))
            assert json.loads(chat.receive_text())["type"] == "pong", "the chat socket is live"
            assert client.portal.call(lambda: admitted()) == (2, 2)
            statuses = {item["domain"]: item["state"] for item in client.portal.call(block_websocket)}
            assert statuses[WEBSOCKET_DOMAIN] == "blocked" and statuses[HTTP_DOMAIN] == "active"
            # Both open sockets close with the code and typed reason the cockpit renders.
            assert _frames_until_close(chat) == ([], (1013, "interface_blocked"))
            assert _frames_until_close(board)[1] == (1013, "interface_blocked")
        # Leaving the blocks ran each endpoint to its end: nothing stays admitted or registered.
        assert client.portal.call(lambda: admitted()) == (0, 0)
        assert ws_manager.active_count == 0
        # A new handshake is refused the same way, and HTTP is still served.
        with client.websocket_connect("/ws/chat") as late:
            assert _frames_until_close(late) == ([], (1013, "interface_blocked"))
        assert client.get("/api/runtime/status").json()["interface_runtime"]["domains"][2]["state"] == "blocked"
        assert client.get("/api/tools").status_code == 200
    finally:
        _close_sync_client_with_db(patches, stack)
    assert not interface_gate.attached, "the real lifespan detached the gate at shutdown"


# ------------------------------------------------------------------ #1352 at the socket

@pytest.mark.asyncio
async def test_an_idle_socket_is_woken_closed_and_its_endpoint_runs_its_disconnect_path(db):
    await _seed()
    gate = await _attached_gate()
    endpoint = TurnEndpoint()
    peer, task = _connect(gate, endpoint)
    await endpoint.accepted.wait()
    assert gate.admitted[WEBSOCKET_DOMAIN].count == 1
    # The domain leaves ready while the endpoint waits for the client's next message.
    await _set_row(WEBSOCKET_DOMAIN, state="blocked", epoch=2)
    await gate.refresh()
    await task
    assert peer.sent == [{"type": "websocket.accept"}, BLOCKED_CLOSE]
    assert endpoint.disconnects == [{"type": "websocket.disconnect", "code": 1013, "reason": "interface_blocked"}]
    assert gate.admitted[WEBSOCKET_DOMAIN].count == 0 and not gate.admitted[WEBSOCKET_DOMAIN].sockets
    # Another domain leaving ready closes nothing of the WebSocket domain.
    other = TurnEndpoint()
    await _set_row(WEBSOCKET_DOMAIN, state="ready", epoch=3)
    await gate.refresh()
    peer2, task2 = _connect(gate, other)
    await other.accepted.wait()
    await _set_row(HTTP_DOMAIN, state="blocked", epoch=2)
    await gate.refresh()
    assert not peer2.closed.is_set() and not task2.done()
    peer2.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
    await task2
    assert other.disconnects == [{"type": "websocket.disconnect", "code": 1000}]


@pytest.mark.asyncio
async def test_a_turn_running_when_the_domain_leaves_ready_finishes_and_is_delivered_before_the_close(db):
    await _seed()
    gate = await _attached_gate()
    endpoint = TurnEndpoint()
    peer, task = _connect(gate, endpoint)
    await endpoint.accepted.wait()
    peer.inbox.put_nowait({"type": "websocket.receive", "text": "hello"})
    await endpoint.turn_started.wait()
    await _set_row(WEBSOCKET_DOMAIN, state="blocked", epoch=2)
    await gate.refresh()
    assert not peer.closed.is_set(), "admitted work is never cut"
    # A client message queued behind the turn is new work: refused by the close, never run.
    peer.inbox.put_nowait({"type": "websocket.receive", "text": "queued"})
    endpoint.turn_release.set()
    await task
    assert peer.sent == [{"type": "websocket.accept"}, {"type": "websocket.send", "text": "final:hello"},
                         BLOCKED_CLOSE]
    assert endpoint.turns == ["hello"]
    assert endpoint.disconnects[0]["code"] == 1013


@pytest.mark.asyncio
async def test_a_lost_cordis_child_closes_the_socket_at_its_next_client_message(db):
    from tests.test_cordis_services_core import _boot_host
    await _seed()
    digest = "f" * 64
    await _set_row(WEBSOCKET_DOMAIN, owner_kind="cordis", epoch=2, composition_digest=digest)
    host = _boot_host({WEBSOCKET_DOMAIN: digest})
    gate = await _attached_gate(host)
    endpoint = TurnEndpoint()
    peer, task = _connect(gate, endpoint)
    await endpoint.accepted.wait()
    # The child stops proving its plugin: no refresh and no timer notices; the next message does.
    host.state = "blocked"
    peer.inbox.put_nowait({"type": "websocket.receive", "text": "after the loss"})
    await task
    assert endpoint.turns == [], "the message on an unserved socket never reaches the endpoint"
    assert peer.sent[-1] == BLOCKED_CLOSE and endpoint.disconnects[0]["code"] == 1013


@pytest.mark.asyncio
async def test_frames_sent_after_the_gate_closed_the_socket_are_not_written(db):
    await _seed()
    gate = await _attached_gate()
    late_sends, accepted = asyncio.Event(), asyncio.Event()

    async def endpoint(scope, receive, send):
        await receive()
        await send({"type": "websocket.accept"})
        accepted.set()
        message = await receive()
        assert message["type"] == "websocket.disconnect"
        # An endpoint's own error path may still try to send or close: no recipient, nothing written.
        await send({"type": "websocket.send", "text": "too late"})
        await send({"type": "websocket.close", "code": 1011})
        assert (await receive())["type"] == "websocket.disconnect"
        late_sends.set()
    peer, task = _connect(gate, endpoint)
    await accepted.wait()
    await gate.transition(WEBSOCKET_DOMAIN, _noop_flip)
    await task
    assert late_sends.is_set()
    assert peer.sent == [{"type": "websocket.accept"}, BLOCKED_CLOSE]


async def _noop_flip():
    return {"moved": True}


# ------------------------------------------------------------------ #1353 drain


@pytest.mark.asyncio
async def test_a_websocket_owner_transition_waits_for_the_running_turn_then_flips(db):
    await _seed()
    gate = await _attached_gate()
    waiting = _observe_drain(gate)
    endpoint = TurnEndpoint()
    peer, task = _connect(gate, endpoint)
    await endpoint.accepted.wait()
    peer.inbox.put_nowait({"type": "websocket.receive", "text": "turn"})
    await endpoint.turn_started.wait()
    order = []

    async def flip():
        order.append(("flip", list(peer.sent), endpoint.disconnects[:]))
        return {"epoch": 2}
    transition = asyncio.ensure_future(gate.transition(WEBSOCKET_DOMAIN, flip))
    await waiting.wait()
    # Admission is closed: a new handshake is accepted and closed 1013 without reaching its endpoint.
    refused_endpoint = TurnEndpoint()
    refused, refused_task = _connect(gate, refused_endpoint)
    await refused_task
    assert refused.sent == [{"type": "websocket.accept"}, BLOCKED_CLOSE] and not refused_endpoint.accepted.is_set()
    status = {item["domain"]: item for item in gate.status()}[WEBSOCKET_DOMAIN]
    assert (status["state"], status["reason"]) == ("draining", DRAINING_REASON)
    assert not transition.done() and order == []
    endpoint.turn_release.set()
    assert await transition == {"epoch": 2}
    await task
    # The flip ran only after the turn's final frame and the close, with the endpoint already ended.
    assert order == [("flip", [{"type": "websocket.accept"}, {"type": "websocket.send", "text": "final:turn"},
                               BLOCKED_CLOSE], [{"type": "websocket.disconnect", "code": 1013,
                                                 "reason": "interface_blocked"}])]
    assert gate.last_drain[WEBSOCKET_DOMAIN] == {"outcome": "transitioned", "reason": None, "drained": 1}
    assert gate.check(WEBSOCKET_DOMAIN) is None, "the domain serves again under the row the flip left"


class HeldApp:
    """An HTTP app whose requests stay in flight until released."""

    def __init__(self) -> None:
        self.entered: list[str] = []
        self.entered_event = asyncio.Event()
        self.release: dict[str, asyncio.Event] = {}

    async def __call__(self, scope, receive, send):
        path = scope["path"]
        self.entered.append(path)
        self.entered_event.set()
        await self.release.setdefault(path, asyncio.Event()).wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": path.encode()})


def _request(gate, app, path):
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
    scope = {"type": "http", "path": path, "method": "GET", "headers": [], "state": {"operator": object()}}
    return sent, asyncio.ensure_future(InterfaceDomainMiddleware(app, gate)(scope, receive, send))


async def _entered(app: HeldApp, path: str) -> None:
    while path not in app.entered:
        app.entered_event.clear()
        await app.entered_event.wait()


@pytest.mark.asyncio
async def test_shutdown_aborts_a_waiting_drain_before_the_flip(db):
    await _seed()
    gate = await _attached_gate()
    waiting = _observe_drain(gate)
    app = HeldApp()
    sent, held = _request(gate, app, "/api/tools")
    await _entered(app, "/api/tools")

    async def flip():
        raise AssertionError("no owner move during shutdown")
    transition = asyncio.ensure_future(gate.transition(HTTP_DOMAIN, flip))
    await waiting.wait()
    gate.detach()  # the lifespan's first teardown step
    with pytest.raises(CompositionBindingError) as aborted:
        await transition
    assert aborted.value.reason_code == DRAIN_SHUTDOWN_REASON
    assert gate.last_drain[HTTP_DOMAIN] == {"outcome": "aborted", "reason": DRAIN_SHUTDOWN_REASON, "drained": 1}
    # The admitted request still runs to its end.
    app.release["/api/tools"].set()
    await held
    assert sent[0]["status"] == 200


@pytest.mark.asyncio
async def test_the_operator_going_away_aborts_the_drain_and_reopens_admission(db):
    await _seed()
    gate = await _attached_gate()
    waiting = _observe_drain(gate)
    app = HeldApp()
    sent, held = _request(gate, app, "/api/tools")
    await _entered(app, "/api/tools")
    gone = asyncio.Event()
    flips = []

    async def flip():
        flips.append(True)
    transition = asyncio.ensure_future(gate.transition(HTTP_DOMAIN, flip, until_cancelled=gone.wait))
    await waiting.wait()
    refused, refused_task = _request(gate, app, "/api/goals")
    await refused_task
    assert refused[0]["status"] == 503
    assert json.loads(refused[1]["body"])["detail"]["code"] == DRAINING_REASON
    gone.set()
    with pytest.raises(CompositionBindingError) as aborted:
        await transition
    assert aborted.value.reason_code == DRAIN_ABORTED_REASON and flips == []
    assert gate.check(HTTP_DOMAIN) is None, "the unchanged row serves again"
    assert gate.last_drain[HTTP_DOMAIN]["outcome"] == "aborted"
    app.release["/api/tools"].set()
    await held
    assert sent[0]["status"] == 200


@pytest.mark.asyncio
async def test_a_settings_drain_waits_only_for_what_was_admitted_before_it(db):
    """D3: the settings floor keeps admitting during its own transition; those requests are not waited for."""
    await _seed()
    gate = await _attached_gate()
    waiting = _observe_drain(gate)
    app = HeldApp()
    _, before = _request(gate, app, "/api/settings/before")
    await _entered(app, "/api/settings/before")
    flips = []

    async def flip():
        flips.append(list(app.entered))
    transition = asyncio.ensure_future(gate.transition(SETTINGS_DOMAIN, flip))
    await waiting.wait()
    _, during = _request(gate, app, "/api/settings/during")
    await _entered(app, "/api/settings/during")  # served, not refused (D3)
    assert {item["domain"]: item["state"] for item in gate.status()}[SETTINGS_DOMAIN] == "degraded"
    app.release["/api/settings/before"].set()
    await before
    await transition
    assert flips == [["/api/settings/before", "/api/settings/during"]] and not during.done()
    app.release["/api/settings/during"].set()
    await during
    assert gate.admitted[SETTINGS_DOMAIN].count == 0


@pytest.mark.asyncio
async def test_one_transition_per_interface_domain_at_a_time(db):
    await _seed()
    gate = await _attached_gate()
    waiting = _observe_drain(gate)
    app = HeldApp()
    _, held = _request(gate, app, "/api/tools")
    await _entered(app, "/api/tools")
    first = asyncio.ensure_future(gate.transition(HTTP_DOMAIN, _noop_flip))
    await waiting.wait()
    with pytest.raises(CompositionBindingError) as refused:
        await gate.transition(HTTP_DOMAIN, _noop_flip)
    assert refused.value.reason_code == "composition_transition_in_progress"
    app.release["/api/tools"].set()
    await held
    assert await first == {"moved": True}
    # Nothing admitted: the drain has nothing to wait for and flips at once.
    assert await gate.transition(HTTP_DOMAIN, _noop_flip) == {"moved": True}
    assert gate.last_drain[HTTP_DOMAIN] == {"outcome": "transitioned", "reason": None, "drained": 0}


@pytest.mark.asyncio
async def test_an_unattached_gate_has_nothing_to_drain_and_flips_directly():
    gate = InterfaceGate()
    assert await gate.transition(HTTP_DOMAIN, _noop_flip) == {"moved": True}
    with pytest.raises(ValueError):
        await gate.transition("seraph.memory.v1", _noop_flip)


@pytest.mark.asyncio
async def test_client_gone_returns_only_on_the_disconnect():
    from types import SimpleNamespace
    from src.api.runtime_composition import _client_gone
    messages = asyncio.Queue()
    messages.put_nowait({"type": "http.request", "body": b"", "more_body": False})
    messages.put_nowait({"type": "http.disconnect"})
    request = SimpleNamespace(receive=messages.get)
    await _client_gone(request)
    assert messages.empty()


@pytest.mark.asyncio
async def test_the_composition_api_drains_in_flight_http_requests_before_the_owner_moves(db, monkeypatch):
    """Through the real API, real operator auth and the real middleware stack."""
    import httpx
    from config.settings import settings
    from src.api.auth import _reset_login_throttle_for_tests
    from tests.support.application import serving_app
    from src.db.engine import get_session
    from src.runtime_plugins import bridge
    from src.runtime_plugins.cutover import transition_domain
    from src.runtime_plugins.ownership import inventory
    from tests.test_cordis_services_core import _boot_host
    _reset_login_throttle_for_tests()
    for name, value in (("operator_auth_allow_unauthenticated_tests", False),
                        ("operator_auth_secret", "interface-drain-private-secret"),
                        ("operator_auth_secret_hash", ""), ("operator_auth_allowed_hosts", "test"),
                        ("operator_auth_allowed_origins", "http://localhost:3001"),
                        ("operator_auth_cookie_secure", False)):
        monkeypatch.setattr(settings, name, value)
    await _seed()
    digests = {domain: f"{index}" * 64 for index, domain in enumerate(INTERFACE_DOMAINS, start=1)}
    proving = _boot_host(digests)
    await transition_domain(SETTINGS_DOMAIN, "cordis", host=proving, actor="operator:test")
    # The app and its composition middleware import the production host at
    # module scope. Load them before substituting the proof-only transition host.
    app = serving_app()
    monkeypatch.setattr(bridge, "cordis_host", proving)
    await interface_gate.attach(proving, bundles=None, audit=False)
    waiting = asyncio.Event()
    original = interface_gate._wait_drained

    async def observed(*args, **kwargs):
        waiting.set()
        return await original(*args, **kwargs)
    monkeypatch.setattr(interface_gate, "_wait_drained", observed)
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_request():
        entered.set()
        await release.wait()
        async with get_session() as session:
            row = (await inventory(session))[HTTP_DOMAIN]
        return {"owner_kind": row.owner_kind, "epoch": row.epoch}
    app.add_api_route("/api/held-1353", held_request, methods=["GET"])
    try:
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                              headers={"origin": "http://localhost:3001"}) as client,
            asyncio.TaskGroup() as requests,
        ):
            assert (await client.post("/api/auth/login", json={"password": "interface-drain-private-secret"})
                    ).status_code == 200
            listed = {item["runtime_domain"]: item for item in
                      (await client.get("/api/runtime/composition/domains")).json()["domains"]}
            epoch = listed[HTTP_DOMAIN]["epoch"]
            in_flight = requests.create_task(client.get("/api/held-1353"))
            await entered.wait()
            # A stale request is refused before anything drains.
            stale = await client.post(f"/api/runtime/composition/domains/{HTTP_DOMAIN}/owner", json={
                "target": "cordis", "expected_epoch": epoch + 5, "confirm_domain": HTTP_DOMAIN})
            assert stale.status_code == 409 and stale.json()["detail"]["code"] == "composition_owner_changed"
            assert interface_gate.check(HTTP_DOMAIN) is None
            moving = requests.create_task(client.post(f"/api/runtime/composition/domains/{HTTP_DOMAIN}/owner", json={
                "target": "cordis", "expected_epoch": epoch, "confirm_domain": HTTP_DOMAIN}))
            await waiting.wait()
            # New HTTP requests get the typed 503; the settings floor and management stay served.
            refused = await client.get("/api/tools")
            assert refused.status_code == 503
            detail = refused.json()["detail"]
            assert (detail["code"], detail["state"], detail["domain"], detail["recovery_action"]) == (
                DRAINING_REASON, "draining", HTTP_DOMAIN, "finish_owner_transition")
            assert (await client.get("/api/settings/artifact-storage")).status_code == 200
            runtime = (await client.get("/api/runtime/status")).json()["interface_runtime"]
            assert {item["domain"]: item["state"] for item in runtime["domains"]}[HTTP_DOMAIN] == "draining"
            assert not moving.done()
            release.set()
            # The request admitted under the old owner finished under it: the row had not moved yet.
            finished = await in_flight
            assert finished.status_code == 200 and finished.json() == {"owner_kind": "legacy", "epoch": epoch}
            moved = await moving
            assert moved.status_code == 200, moved.text
            assert (moved.json()["transition"]["owner_kind"], moved.json()["transition"]["epoch"]) == (
                "cordis", epoch + 1)
            assert (await client.get("/api/tools")).status_code == 200
            runtime = (await client.get("/api/runtime/status")).json()["interface_runtime"]
            assert runtime["last_drain"][HTTP_DOMAIN] == {"outcome": "transitioned", "reason": None, "drained": 1}
    finally:
        interface_gate.detach()
        _reset_login_throttle_for_tests()


@pytest.mark.parametrize("path", ["transitioned", "aborted"])
@pytest.mark.asyncio
async def test_no_request_is_admitted_under_the_old_activation_while_the_post_flip_refresh_reads(db, path):
    """Review B1 on #1396: the draining block lasts until the refresh replaced the activation."""
    await _seed()
    gate = await _attached_gate()
    seen = []
    original = gate.refresh

    async def observed_refresh():
        # What a request arriving during the refresh's own inventory read is told.
        seen.append(gate.check(HTTP_DOMAIN))
        return await original()
    gate.refresh = observed_refresh
    gone = asyncio.Event()
    app = HeldApp()

    async def flip():
        await _set_row(HTTP_DOMAIN, state="blocked", epoch=2)  # the new row blocks the domain
        return {"moved": True}
    if path == "transitioned":
        await gate.transition(HTTP_DOMAIN, flip)
        assert gate.check(HTTP_DOMAIN).reason == "interface_owner_blocked"
    else:
        _, held = _request(gate, app, "/api/tools")
        await _entered(app, "/api/tools")
        waiting = _observe_drain(gate)
        transition = asyncio.ensure_future(gate.transition(HTTP_DOMAIN, flip, until_cancelled=gone.wait))
        await waiting.wait()
        gone.set()
        with pytest.raises(CompositionBindingError):
            await transition
        app.release["/api/tools"].set()
        await held
        assert gate.check(HTTP_DOMAIN) is None, "the unchanged row serves again after the refresh"
    assert [block.reason for block in seen] == [DRAINING_REASON]
    assert not gate.draining


@pytest.mark.asyncio
async def test_a_failed_cancellation_watcher_is_logged_and_the_drain_keeps_waiting(db, caplog):
    await _seed()
    gate = await _attached_gate()
    app = HeldApp()
    _, held = _request(gate, app, "/api/tools")
    await _entered(app, "/api/tools")
    watcher_failed = asyncio.Event()
    flips = []

    async def broken_watcher():
        watcher_failed.set()
        raise RuntimeError("receive channel broke")

    async def flip():
        flips.append(gate.admitted.get(HTTP_DOMAIN))
        return {"moved": True}
    transition = asyncio.ensure_future(gate.transition(HTTP_DOMAIN, flip, until_cancelled=broken_watcher))
    await watcher_failed.wait()
    assert not transition.done() and flips == [], "a failed watcher is not a cancellation"
    app.release["/api/tools"].set()
    await held
    assert await transition == {"moved": True}
    assert any("cancellation watcher failed" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_a_close_to_a_client_that_already_went_away_still_ends_the_endpoint(db):
    await _seed()
    gate = await _attached_gate()
    endpoint = TurnEndpoint()
    peer, task = _connect(gate, endpoint)
    await endpoint.accepted.wait()
    peer.client_gone = True
    await _set_row(WEBSOCKET_DOMAIN, state="blocked", epoch=2)
    await gate.refresh()
    await task
    assert endpoint.disconnects == [{"type": "websocket.disconnect", "code": 1013, "reason": "interface_blocked"}]
    assert gate.admitted[WEBSOCKET_DOMAIN].count == 0


def test_the_close_reason_the_cockpit_renders_is_the_handshake_reason():
    assert (interfaces.WEBSOCKET_BLOCKED_CODE, interfaces.WEBSOCKET_BLOCKED_REASON) == (1013, "interface_blocked")
    assert interfaces.interface_recovery(DRAINING_REASON)[0] == "finish_owner_transition"

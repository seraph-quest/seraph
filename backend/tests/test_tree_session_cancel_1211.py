"""#1211 PR B: a caller that goes away is not a broken session.

On the supervisor's channel a fenced session stops the whole worker, so only a broken channel may fence. A caller
cancelled with a call in flight (a WebSocket that closed, a turn that was cancelled) leaves the call to the session:
its native callbacks are still served, their effects recorded as they happen, and its reply is read and dropped. The
worker keeps serving. Losing the session before the reply is still the fence it always was.
"""
from __future__ import annotations

import asyncio
import json
import struct
import time
from types import MappingProxyType, SimpleNamespace

import pytest

from src.runtime_plugins.bridge import CordisHost, HostBlocked
from src.runtime_plugins.contracts import succeeded
from src.runtime_plugins.dispatch import OriginalServiceInvocation
from src.runtime_plugins.protocol import encode_frame
from tests.support.clock import fake_clock, timers_pending  # noqa: F401 - fixture

BLOCKED = {"status": "blocked", "reason_code": "native_fixture_denied", "memory_status": "no_learning"}


class Session:
    """The worker's end of one session on the tree channel: what the host writes, and a reader to feed replies."""

    def __init__(self) -> None:
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.returncode = None
        self.orderly_only = True
        self.written: list[dict] = []
        self._changed = asyncio.Condition()
        self._in = 0

    def write(self, data: bytes) -> None:
        offset = 0
        while offset < len(data):
            (length,) = struct.unpack(">I", data[offset:offset + 4])
            self.written.append(json.loads(data[offset + 4:offset + 4 + length]))
            offset += 4 + length

    async def drain(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    # The host's teardown of a lost session: the session ends, nothing else.
    def terminate(self) -> None:
        self.returncode = -15

    kill = terminate

    async def wait(self) -> int:
        return self.returncode

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        return None

    async def frame(self, predicate) -> dict:
        """The first written frame that matches, once the host has written it."""
        async with self._changed:
            await self._changed.wait_for(lambda: any(predicate(frame) for frame in self.written))
        return next(frame for frame in self.written if predicate(frame))

    def reply(self, request: dict, payload: dict, **changes) -> None:
        """The tree's next frame: a response to ``request``, or (with changes) a callback inside it."""
        self._in += 1
        self.stdout.feed_data(encode_frame({**request, "seq": self._in, "kind": "response", "payload": payload,
                                            **changes}))


def _host(dispatch) -> tuple[CordisHost, Session, list[str]]:
    host = CordisHost(service_dispatch=dispatch)
    host.boot_nonce = "a" * 64
    host.reviewed = SimpleNamespace(package_digest="b" * 64, composition_digest="c" * 64)
    host.state, host._cleanup_state = "ready", "pending"
    host._session_admitted = True
    session = Session()
    host.process = session
    lost: list[str] = []
    host.on_session_lost = lost.append
    host._task("stdout", host._read_loop())
    return host, session, lost


def _scope(host: CordisHost) -> OriginalServiceInvocation:
    from src.runtime_plugins.ownership import (BINDING_SCHEMA, CompositionDependency, RuntimeCompositionBinding,
                                               closure_dependencies, method_closure)
    origin, branch = "capabilities.list", "artifact"
    binding = RuntimeCompositionBinding("seraph.capabilities.v1", origin, branch, method_closure(origin, branch),
        tuple(CompositionDependency(domain, "cordis", index + 1, "d" * 64)
              for index, domain in enumerate(closure_dependencies(origin, branch))),
        host.reviewed.package_digest, host.reviewed.composition_digest, False, BINDING_SCHEMA)
    witness = MappingProxyType({"invocation_ref": "job:original", "package_digest": host.reviewed.package_digest,
                                "host_composition_digest": host.reviewed.composition_digest,
                                "original_deadline_at": int(time.time() * 1000) + 30_000})
    return OriginalServiceInvocation(witness, binding, host.boot_nonce)


async def _cancelled(host: CordisHost, session: Session, scope) -> dict:
    """Start a call, wait until its request is on the channel, then cancel its caller."""
    call = asyncio.create_task(host.request_service("audit.append", {"event_ref": "candidate:original"},
                                                    original_scope=scope))
    request = await session.frame(lambda frame: frame["kind"] == "request" and frame["method"] == "audit.append")
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    return request


async def _still_serving(host: CordisHost, session: Session, scope) -> None:
    """A later call on the same session is answered: the session (and so the worker) went on."""
    call = asyncio.create_task(host.request_service("audit.append", {"event_ref": "candidate:later"},
                                                    original_scope=scope))
    request = await session.frame(lambda frame: frame["kind"] == "request"
                                  and frame["payload"] == {"event_ref": "candidate:later"})
    session.reply(request, BLOCKED)
    assert await call == BLOCKED


async def _close(host: CordisHost) -> None:
    host._session_admitted = False  # the test's own teardown, not a lost session
    host.state = "stopped"
    host._tasks["stdout"].cancel()
    await asyncio.gather(host._tasks["stdout"], return_exceptions=True)


@pytest.mark.asyncio
async def test_a_websocket_closed_during_a_plugin_call_leaves_the_session_and_the_worker_serving():
    host, session, lost = _host(dispatch=object())
    scope = _scope(host)
    try:
        # The WebSocket handler's task is cancelled when the client goes away mid-call.
        request = await _cancelled(host, session, scope)
        assert lost == [] and host.admitting
        assert host._pending[request["request_id"]].abandoned
        # The tree answers later: the reply is read and dropped, not a protocol error.
        session.reply(request, BLOCKED)
        await _still_serving(host, session, scope)
        assert lost == [] and host.admitting and host.state == "ready"
        assert host._pending == {}
    finally:
        await _close(host)


@pytest.mark.asyncio
async def test_a_turn_cancelled_during_an_effectful_call_still_records_the_effect_and_drops_the_reply():
    effects = []

    class Native:
        async def dispatch(self, request, *, called_scope):
            # The effect happens and is recorded here, with its real outcome, as the callback is served.
            effects.append(request["payload"]["event_ref"])
            return succeeded("audit.append", {"receipt_ref": "receipt:effect", "revision": 1})

    host, session, lost = _host(dispatch=Native())
    scope = _scope(host)
    try:
        request = await _cancelled(host, session, scope)
        # After the caller is gone, the plugin's effect still arrives as a callback inside the original call ...
        session.reply(request, {"event_ref": "candidate:effect"}, kind="request", request_id=f"c-{session._in + 1}")
        answer = await session.frame(lambda frame: frame["kind"] == "response" and frame["request_id"] == "c-1")
        assert answer["payload"]["value"] == {"receipt_ref": "receipt:effect", "revision": 1}
        assert effects == ["candidate:effect"]
        # ... and the original's reply follows; nothing is recorded as Unknown and nothing is fenced.
        session.reply(request, BLOCKED)
        await _still_serving(host, session, scope)
        assert lost == [] and host.admitting and host._cleanup_state == "pending"
        assert host._pending == {}
    finally:
        await _close(host)


@pytest.mark.asyncio
async def test_a_session_lost_before_the_reply_of_an_abandoned_call_is_still_fenced():
    host, session, lost = _host(dispatch=object())
    scope = _scope(host)
    try:
        await _cancelled(host, session, scope)
        session.stdout.feed_eof()
        await host._tasks["stdout"]
        # Nobody can prove what the lost tree did with the call: the session fences and the worker stops.
        assert lost[0] == "protocol_rejected_or_pipe_lost"
        assert set(lost[1:]) <= {"plugin_tree_channel_closed"}
        assert not host.admitting and host._pending == {}
        with pytest.raises(HostBlocked):
            await host.request_service("audit.append", {"event_ref": "candidate:after"}, original_scope=scope)
    finally:
        if host._cleanup_task is not None:
            host._cleanup_task.cancel()
            await asyncio.gather(host._cleanup_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_an_abandoned_call_still_ends_at_its_own_deadline(fake_clock):  # noqa: F811
    """The caller went away, but the call keeps its deadline: with no reply by then the session fences, as for
    any call past its deadline, and the invocation is released."""
    host, session, lost = _host(dispatch=object())
    scope = _scope(host)
    try:
        request = await _cancelled(host, session, scope)
        watch = host._tasks[f"abandoned-{request['request_id']}"]
        assert "job:original" in host._native_inflight  # no second original while this one may still run
        [remaining] = await timers_pending(fake_clock, what="the abandoned call waits on its own deadline")
        assert remaining <= (request["deadline_at"] - int(fake_clock.time() * 1000)) / 1000
        fake_clock.advance(remaining)
        await watch
        assert lost[0] == "rpc_failed_or_deadline_expired"
        assert host._pending == {} and host._native_inflight == set()
    finally:
        if host._cleanup_task is not None:
            host._cleanup_task.cancel()
            await asyncio.gather(host._cleanup_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_an_abandoned_deadline_during_a_stop_leaves_the_call_to_the_stop(fake_clock):  # noqa: F811
    """A stop under way (quiescing) owns every call still open: an abandoned call's deadline passing then does not
    fence the session, and the call keeps its invocation until the stop settles it."""
    host, session, lost = _host(dispatch=object())
    scope = _scope(host)
    try:
        request = await _cancelled(host, session, scope)
        watch = host._tasks[f"abandoned-{request['request_id']}"]
        [remaining] = await timers_pending(fake_clock, what="the abandoned call waits on its own deadline")
        host.state = "quiescing"  # what stop() sets before it drains
        fake_clock.advance(remaining)
        await watch
        assert lost == [] and host._cleanup_task is None
        assert request["request_id"] in host._pending and "job:original" in host._native_inflight
    finally:
        await _close(host)

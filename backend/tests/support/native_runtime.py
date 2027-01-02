"""Shared in-process ``NativeCompositionHost`` fixtures and helpers (#1026).

Replaces Node.js ``CordisHost`` child spawns for the W4-A1..A3 governed
service, cutover, maintenance, memory, agent-loop, and vertical test suites.
All external sockets and DNS lookups are denied, and no live/paid/local
inference calls are permitted.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, closing
from dataclasses import replace
import inspect
import json
from pathlib import Path
import socket
import sqlite3
from types import MappingProxyType
from typing import Any

import pytest_asyncio
from smolagents.models import ChatMessage, ChatMessageToolCall, ChatMessageToolCallFunction, Model
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from config.settings import RuntimeCompositionMode, settings
from src.db.engine import create_database_engine, get_session, override_session_factory
from src.runtime_plugins.dispatch import NativeServiceDispatcher
from src.runtime_plugins.native_host import (
    NativeCompositionHost,
    NativeReviewedComposition,
    NativeServiceSpec,
    default_native_service_specs,
)
from src.runtime_plugins.ownership import (
    DOMAINS,
    CompositionDependency,
    composition_writer,
    inventory,
    legacy_composition_digest,
    seed_legacy_inventory_sync,
    transition_owner,
)
from src.utils.background import drain_tracked_tasks, join_tracked_threads
from src.workflows.job_runtime import DurableJobRepository
from src.workspace.lifecycle import lifecycle_fence_marker

AGENT_LOOP = "seraph.agent-loop.v1"


def deny_sockets(monkeypatch: Any) -> None:
    """Deny all outbound socket connections and DNS lookups inside a test."""

    def denied(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("external transport denied in native runtime tests")

    for target, name in (
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (socket, "create_connection"),
        (socket, "getaddrinfo"),
    ):
        monkeypatch.setattr(target, name, denied)


def create_test_engine(path: Path):
    """Build an isolated SQLite database engine using production settings."""
    return create_database_engine(f"sqlite+aiosqlite:///{path}")


@pytest_asyncio.fixture
async def service_db(tmp_path: Path, monkeypatch: Any) -> AsyncIterator[Path]:
    """Isolated SQLite workspace DB with seeded legacy composition inventory."""
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(root))
    monkeypatch.setattr(settings, "runtime_composition_mode", RuntimeCompositionMode.NATIVE)
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "isolated-1007-core")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    deny_sockets(monkeypatch)
    db_path = root / "seraph.db"
    engine = create_test_engine(db_path)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
            assert await connection.run_sync(seed_legacy_inventory_sync) == len(DOMAINS)
            # A non-empty inventory is never reseeded or repaired.
            assert await connection.run_sync(seed_legacy_inventory_sync) == 0
        factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        with override_session_factory(factory):
            try:
                yield db_path
            finally:
                await drain_tracked_tasks(timeout_seconds=5.0)
                await asyncio.to_thread(join_tracked_threads, timeout_seconds=5.0)
    finally:
        await engine.dispose()


async def operator_session():
    """Create and return an authenticated Root operator session."""
    from src.auth.service import create_session

    _, operator = await create_session()
    return operator


async def seed_composition_inventory() -> None:
    """Seed the canonical legacy composition inventory into the current test DB."""
    async with get_session() as db:
        await db.run_sync(lambda session: seed_legacy_inventory_sync(session.connection()))


def replace_plugin_digest(
    host: NativeCompositionHost,
    domain: str,
    digest: str,
) -> NativeReviewedComposition:
    """Return and install a copy of ``host.reviewed`` with one plugin digest replaced.

    ``NativeReviewedComposition.plugin_digests`` is a ``MappingProxyType`` and
    cannot be mutated in place.
    """
    if host.reviewed is None:
        raise AssertionError("native host has no reviewed composition")
    updated = replace(
        host.reviewed,
        plugin_digests=MappingProxyType({**host.reviewed.plugin_digests, domain: digest}),
    )
    host.reviewed = updated
    return updated


async def cutover_native_domain(
    host: NativeCompositionHost,
    domain: str = AGENT_LOOP,
    *,
    to: str = "native",
) -> int:
    """Fenced owner transition: ready -> draining -> blocked(epoch+1) -> ready(boot proof)."""
    if host.reviewed is None:
        raise AssertionError("native host must be started before cutover")
    async with get_session() as db:
        row = (await inventory(db))[domain]
        current = CompositionDependency(domain, row.owner_kind, row.epoch, row.composition_digest)
        state = row.state
    digest = (
        host.reviewed.plugin_digests[domain]
        if to in {"native", "cordis"}
        else legacy_composition_digest(domain)
    )
    epoch = current.epoch + 1
    target = CompositionDependency(domain, to, epoch, digest)
    with lifecycle_fence_marker():
        for expected, expected_state, owner, at, next_state, proof in (
            (current, state, current.owner_kind, current.epoch, "draining", None),
            (current, "draining", to, epoch, "blocked", None),
            (target, "blocked", to, epoch, "ready", host),
        ):
            if next_state == "draining" and expected_state != "ready":
                continue
            async with get_session() as db:
                async with composition_writer(db):
                    await transition_owner(
                        db,
                        runtime_domain=domain,
                        expected=expected,
                        expected_state=expected_state,
                        owner_kind=owner,
                        epoch=at,
                        composition_digest=expected.composition_digest if next_state == "draining" else digest,
                        state=next_state,
                        boot_host=proof,
                    )
    return epoch


@asynccontextmanager
async def native_service_host(
    jobs: DurableJobRepository | None = None,
    *,
    services: Sequence[NativeServiceSpec] | None = None,
    observe: Callable[[dict[str, Any]], Any] | None = None,
) -> AsyncIterator[NativeCompositionHost]:
    """Start an in-process ``NativeCompositionHost`` driving the real dispatcher."""
    await seed_composition_inventory()
    dispatcher = NativeServiceDispatcher(jobs=jobs if jobs is not None else DurableJobRepository())
    if observe is not None:
        original = dispatcher.dispatch

        async def observed(frame: dict[str, Any], **kwargs: Any) -> Any:
            pending = observe(frame)
            if inspect.isawaitable(pending):
                await pending
            return await original(frame, **kwargs)

        dispatcher.dispatch = observed  # type: ignore[method-assign]
    host = NativeCompositionHost(service_dispatch=dispatcher, services=services)
    try:
        snapshot = await host.start()
        assert host.admitting, snapshot
        yield host
    finally:
        await host.stop()
        assert host.snapshot()["cleanup"]["process_reaped"] is True


@pytest_asyncio.fixture
async def native_live_host(
    service_db: Path,
) -> AsyncIterator[tuple[NativeCompositionHost, DurableJobRepository, list[dict[str, Any]]]]:
    """Fixture yielding ``(host, jobs, calls)`` for an in-process native host."""
    _ = service_db
    jobs = DurableJobRepository()
    calls: list[dict[str, Any]] = []
    async with native_service_host(
        jobs,
        observe=lambda frame: calls.append(json.loads(json.dumps(frame))),
    ) as host:
        yield host, jobs, calls


@asynccontextmanager
async def agent_loop_native_host(
    jobs: DurableJobRepository | None = None,
    *,
    services: Sequence[NativeServiceSpec] | None = None,
    native: bool = True,
    observe: Callable[[dict[str, Any]], Any] | None = None,
) -> AsyncIterator[NativeCompositionHost]:
    """Start an in-process native host and optionally cut ``seraph.agent-loop.v1`` to ``native``."""
    async with native_service_host(jobs, services=services, observe=observe) as host:
        if native:
            await cutover_native_domain(host, AGENT_LOOP, to="native")
        yield host


@asynccontextmanager
async def native_service_variant(
    jobs: DurableJobRepository | None = None,
    *,
    services: Sequence[NativeServiceSpec] | None = None,
    mutate: Callable[[list[NativeServiceSpec]], Sequence[NativeServiceSpec]] | None = None,
    observe: Callable[[dict[str, Any]], Any] | None = None,
) -> AsyncIterator[NativeCompositionHost]:
    """Start an in-process ``NativeCompositionHost`` with customized service specs."""
    resolved: Sequence[NativeServiceSpec] | None = services
    if resolved is None and mutate is not None:
        resolved = tuple(mutate(list(default_native_service_specs())))
    async with native_service_host(jobs, services=resolved, observe=observe) as host:
        yield host


class _NoInference:
    """Inference broker sentinel that fails on any contact."""

    def __init__(self) -> None:
        object.__setattr__(self, "contacted", [])

    def __getattr__(self, name: str) -> Any:
        self.contacted.append(name)
        raise AssertionError(f"inference broker contacted: {name}")


def call(name: str, arguments: dict[str, Any], call_id: str = "call-1") -> ChatMessageToolCall:
    """Build a scripted smolagents tool call."""
    return ChatMessageToolCall(
        id=call_id,
        type="function",
        function=ChatMessageToolCallFunction(name=name, arguments=arguments),
    )


def tools(*calls: ChatMessageToolCall, content: str = "") -> ChatMessage:
    """Build a scripted assistant message containing tool calls."""
    return ChatMessage(role="assistant", content=content, tool_calls=list(calls))


def final(answer: str) -> ChatMessage:
    """Build a scripted ``final_answer`` tool-call message."""
    return tools(call("final_answer", {"answer": answer}, "call-final"))


def text(content: str) -> ChatMessage:
    """Build a scripted plain assistant text message."""
    return ChatMessage(role="assistant", content=content, tool_calls=None)


class ScriptedModel(Model):
    """Returns scripted messages in order and records offered tools per call."""

    def __init__(self, script: Sequence[ChatMessage]) -> None:
        super().__init__(model_id="scripted-local")
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    def generate(
        self,
        messages: list[Any],
        stop_sequences: list[str] | None = None,
        tools_to_call_from: list[Any] | None = None,
        **kwargs: Any,
    ) -> ChatMessage:
        _ = (stop_sequences, kwargs)
        self.calls.append({
            "tools": [tool.name for tool in tools_to_call_from or []],
            "messages": len(messages),
        })
        if not self.script:
            raise AssertionError("scripted model exhausted")
        return self.script.pop(0)


def near_scripted_gateway(script: Sequence[ChatMessage]) -> Any:
    """ADR-035 intercepted NEAR TEE gateway returning scripted completions."""
    import httpx
    from tests.test_near_tee_text_slot import NearFixture, _json

    class ScriptedNear(NearFixture):
        def __init__(self) -> None:
            super().__init__()
            self.script = list(script)
            self.calls: list[dict[str, Any]] = []
            self.bodies: list[dict[str, Any]] = []

        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.raw_path.decode() == "/v1/chat/completions":
                self.requests.append(request)
                assert request.url.host == "cloud-api.near.ai", request.url
                body = json.loads(request.content)
                self.bodies.append(body)
                if body.get("stream"):
                    return self._stream(body)
                self.calls.append({
                    "tools": [tool["function"]["name"] for tool in body.get("tools") or []],
                    "messages": len(body["messages"]),
                })
                if not self.script:
                    raise AssertionError("scripted provider exhausted")
                message = self.script.pop(0)
                tool_calls = [
                    {
                        "id": item.id,
                        "type": "function",
                        "function": {
                            "name": item.function.name,
                            "arguments": json.dumps(item.function.arguments),
                        },
                    }
                    for item in message.tool_calls or []
                ]
                self.body_id = f"chatcmpl-scripted-{len(self.bodies)}"
                answer: dict[str, Any] = {"role": "assistant", "content": message.content or None}
                if tool_calls:
                    answer["tool_calls"] = tool_calls
                return _json({
                    "id": self.body_id,
                    "model": body["model"],
                    "choices": [{
                        "index": 0,
                        "finish_reason": "tool_calls" if tool_calls else "stop",
                        "message": answer,
                    }],
                })
            return super().handler(request)

        def _stream(self, body: dict[str, Any]) -> httpx.Response:
            self.calls.append({"tools": [], "messages": len(body["messages"]), "stream": True})
            if not self.script:
                raise AssertionError("scripted provider exhausted")
            message = self.script.pop(0)
            content = message.content or next(
                (item.function.arguments.get("answer", "") for item in message.tool_calls or []),
                "",
            )
            self.body_id = f"chatcmpl-scripted-{len(self.bodies)}"
            events = [
                {
                    "id": self.body_id,
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}}],
                },
                {
                    "id": self.body_id,
                    "model": body["model"],
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                },
            ]
            payload = (
                b"".join(
                    ("data: " + json.dumps(event, separators=(",", ":")) + "\n\n").encode()
                    for event in events
                )
                + b"data: [DONE]\n\n"
            )

            class _SSE(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield payload

            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_SSE())

        def install(self, monkeypatch: Any) -> ScriptedNear:
            real_post, real_stream = httpx.Client.post, httpx.Client.stream
            super().install(monkeypatch)
            monkeypatch.setattr(httpx.Client, "post", real_post)
            monkeypatch.setattr(httpx.Client, "stream", real_stream)
            return self

    return ScriptedNear()


def persisted_copies(text_value: str, *, root: Path | None = None) -> list[str]:
    """Every place outside the canonical memory tables where ``text_value`` rests."""
    workspace = root or Path(settings.workspace_dir)
    found: list[str] = []
    with closing(sqlite3.connect(workspace / "seraph.db")) as connection:
        tables = [row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        for table in tables:
            if table.startswith("memor"):
                continue
            for row in connection.execute(f'SELECT * FROM "{table}"'):
                if any(text_value in str(cell) for cell in row):
                    found.append(table)
                    break
    for path in sorted(workspace.rglob("*")):
        if path.is_file() and not path.name.startswith("seraph.db") and text_value.encode() in path.read_bytes():
            found.append(str(path.relative_to(workspace)))
    return found


__all__ = [
    "AGENT_LOOP",
    "ScriptedModel",
    "_NoInference",
    "agent_loop_native_host",
    "call",
    "create_test_engine",
    "cutover_native_domain",
    "deny_sockets",
    "final",
    "native_live_host",
    "native_service_host",
    "native_service_variant",
    "near_scripted_gateway",
    "operator_session",
    "persisted_copies",
    "replace_plugin_digest",
    "seed_composition_inventory",
    "service_db",
    "text",
    "tools",
]

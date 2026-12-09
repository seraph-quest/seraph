"""Streamed response bodies are closed down to the transport's own generator (#1244)."""

from __future__ import annotations

import asyncio
from contextlib import aclosing, asynccontextmanager

import httpx
import pytest

from src.tools import mcp_manager
from src.utils import http_body
from src.utils.http_body import _nested_generators, close_body, closing_body


@asynccontextmanager
async def unfinished_response():
    """A real loopback response that sends one line and then stays open."""

    disconnected = asyncio.Event()

    async def serve(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\nfirst\n")
            await writer.drain()
            await reader.read()  # returns when the client disconnects
            disconnected.set()
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with httpx.AsyncClient(trust_env=False) as client:
            async with client.stream("GET", f"http://127.0.0.1:{port}/") as response:
                yield response, disconnected


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["aiter_raw", "aiter_bytes", "aiter_text", "aiter_lines"])
async def test_leaving_a_body_early_closes_every_nested_generator(method):
    async with unfinished_response() as (response, disconnected):
        with pytest.raises(ValueError, match="bound"):
            async with closing_body(getattr(response, method)()) as chunks:
                async for _chunk in chunks:
                    generators = _nested_generators(chunks)
                    raise ValueError("bound")
        owners = {generator.ag_code.co_filename.split("site-packages/")[-1].split("/")[0] for generator in generators}
        assert owners == {"httpx", "httpcore"}
        assert [generator for generator in generators if generator.ag_frame is not None] == []
        # The connection is released here, not by a later finalizer task.
        await disconnected.wait()


@pytest.mark.asyncio
async def test_aclosing_alone_leaves_the_nested_generators_open():
    """Why ``closing_body`` exists. If this fails, httpx closes them itself and the helper can go."""

    async with unfinished_response() as (response, _disconnected):
        async with aclosing(response.aiter_bytes()) as chunks:
            await anext(chunks)
            outer, *inner = _nested_generators(chunks)
        assert outer.ag_frame is None
        assert inner and all(generator.ag_frame is not None for generator in inner)
        for generator in inner:
            await generator.aclose()


@pytest.mark.asyncio
async def test_every_generator_is_closed_when_closing_one_fails():
    closed = []

    async def inner():
        try:
            yield b"x"
        finally:
            closed.append("inner")

    async def outer():
        try:
            async for chunk in inner():
                yield chunk
        finally:
            closed.append("outer")
            raise RuntimeError("close failed")

    body = outer()
    await anext(body)
    with pytest.raises(RuntimeError, match="close failed"):
        await close_body(body)
    assert closed == ["outer", "inner"]


@pytest.mark.asyncio
async def test_an_iterator_that_is_not_a_generator_is_closed_once():
    class Body:
        closed = 0

        async def aclose(self):
            self.closed += 1

    body = Body()
    async with closing_body(body):
        pass
    assert body.closed == 1


@pytest.mark.asyncio
async def test_a_cancellation_while_closing_is_not_replaced_by_an_earlier_error():
    async def inner():
        try:
            yield b"x"
        finally:
            raise asyncio.CancelledError

    async def outer():
        try:
            async for chunk in inner():
                yield chunk
        finally:
            raise RuntimeError("close failed")

    body = outer()
    await anext(body)
    with pytest.raises(asyncio.CancelledError):
        await close_body(body)


@pytest.mark.asyncio
async def test_the_mcp_output_limit_closes_every_nested_generator(monkeypatch):
    monkeypatch.setattr(mcp_manager, "TASK_OUTPUT_BYTES", 3)
    closed = []

    async def recording_close(iterator):
        generators = _nested_generators(iterator)
        await close_body(iterator)
        closed.extend(generators)

    monkeypatch.setattr(http_body, "close_body", recording_close)
    async with unfinished_response() as (response, disconnected):
        stream = mcp_manager._BoundedMCPStream(response.stream, sse=False)
        async with aclosing(aiter(stream)) as chunks:
            with pytest.raises(mcp_manager.MCPTaskOutputLimit, match="byte_limit"):
                await anext(chunks)
        assert len(closed) > 1
        assert [generator for generator in closed if generator.ag_frame is not None] == []
        await disconnected.wait()

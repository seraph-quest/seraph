"""Deterministic closing of streamed HTTP response bodies (#1244)."""

from __future__ import annotations

import gc
import inspect
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any


def _nested_generators(iterator: Any) -> list[AsyncGenerator]:
    """``iterator`` and the async generators it is suspended on, outermost first.

    A generator suspended inside ``async for x in inner`` holds ``inner`` only
    on its frame's value stack, which no attribute exposes; the collector's
    view of the frame does.
    """

    chain: list[AsyncGenerator] = []
    pending = [iterator]
    while pending:
        current = pending.pop()
        if inspect.isasyncgen(current) and not any(current is seen for seen in chain):
            chain.append(current)
            pending.extend(gc.get_referents(current))
    return chain


async def close_body(iterator: Any) -> None:
    """Close a response body iterator and every generator nested under it.

    httpx reads a body through nested async generators (``aiter_lines`` ->
    ``aiter_text`` -> ``aiter_bytes`` -> ``aiter_raw`` -> the transport
    stream's own). Closing the outer one does not close the inner ones: they
    would be left to the collector, whose ``aclose()`` tasks run after the
    request, and possibly after its event loop, has ended. Every generator is
    closed even if closing one fails; the first failure is raised, but a
    cancellation that arrives while closing wins over an ordinary error.
    """

    generators = _nested_generators(iterator)
    if not generators:
        # A stream may return a plain iterator, which need not have ``aclose``.
        if (aclose := getattr(iterator, "aclose", None)) is not None:
            await aclose()
        return
    failure: BaseException | None = None
    for generator in generators:
        try:
            await generator.aclose()
        except BaseException as error:  # noqa: BLE001 - re-raised once all are closed
            if failure is None or (isinstance(failure, Exception) and not isinstance(error, Exception)):
                failure = error
    if failure is not None:
        raise failure


@asynccontextmanager
async def closing_body[T](iterator: AsyncIterator[T]) -> AsyncIterator[AsyncIterator[T]]:
    """``contextlib.aclosing`` for an httpx ``aiter_*()`` iterator, nested generators included."""

    try:
        yield iterator
    finally:
        await close_body(iterator)

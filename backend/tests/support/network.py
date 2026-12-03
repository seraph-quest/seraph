"""``deny_sockets``: fail any socket connect for the duration of one test (#1309).

Connector tests are deterministic and provider-free: every provider, OAuth
server and vault transport is a fake object, so a test that reaches the
network is a defect. The fixture replaces ``socket.socket.connect``,
``connect_ex`` and ``sendto`` (which asyncio's transports and
``socket.create_connection`` also use) with a refusal that records the
attempted address and raises ``SocketDenied``. ``SocketDenied`` is an
``OSError`` so the standard library closes the half-made socket on its usual
error path; code under test that swallows ``OSError`` still cannot hide the
attempt, because the guard records it: assert ``deny_sockets.attempts == []``.
Unix-domain socket pairs the event loop makes for itself never call
``connect`` and are unaffected.

Request it by importing it into the test module::

    from tests.support.network import deny_sockets  # noqa: F401 - fixture
"""
from __future__ import annotations

import socket
from typing import Any, Iterator

import pytest


class SocketDenied(OSError):
    """A test under ``deny_sockets`` tried to open a network connection."""


class SocketGuard:
    """What the fixture refused, in order: ``(operation, address)``."""

    def __init__(self) -> None:
        self.attempts: list[tuple[str, Any]] = []

    def _refuse(self, operation: str, address: Any) -> None:
        self.attempts.append((operation, address))
        raise SocketDenied(f"network access denied in a deterministic test: {operation} {address!r}")


@pytest.fixture
def deny_sockets(monkeypatch: pytest.MonkeyPatch) -> Iterator[SocketGuard]:
    guard = SocketGuard()

    def connect(_sock: socket.socket, address: Any) -> None:
        guard._refuse("connect", address)

    def connect_ex(_sock: socket.socket, address: Any) -> int:
        guard._refuse("connect_ex", address)
        return 1

    def sendto(_sock: socket.socket, _data: Any, *args: Any) -> int:
        guard._refuse("sendto", args[-1] if args else None)
        return 0

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    yield guard


__all__ = ["SocketDenied", "SocketGuard", "deny_sockets"]

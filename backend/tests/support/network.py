"""``deny_sockets``: fail any network use for the duration of one test (#1309).

Connector tests are deterministic and provider-free: every provider, OAuth
server and vault transport is a fake object, so a test that reaches the
network is a defect. The fixture refuses, records and raises ``SocketDenied``
for:

* ``connect``, ``connect_ex``, ``sendto`` and ``sendmsg`` on ``socket.socket``
  (which ``socket.create_connection`` and asyncio's transports use);
* the same calls on a raw ``_socket.socket`` made while the fixture is active
  (the module attribute is replaced by a refusing subclass);
* name resolution: ``getaddrinfo``, ``gethostbyname``, ``gethostbyname_ex``
  and ``gethostbyaddr`` (DNS happens before any connect).

``SocketDenied`` is an ``OSError`` so the standard library closes a half-made
socket on its usual error path. Code under test that swallows ``OSError``
cannot hide the attempt: the guard records it and the fixture fails the test
at teardown unless ``attempts`` is empty. A test that probes the guard itself
takes the attempts it expects with ``guard.take()``.

Unix-domain socket pairs the event loop makes for itself never connect and
are unaffected.

Request it by importing it into the test module::

    from tests.support.network import deny_sockets  # noqa: F401 - fixture
"""
from __future__ import annotations

import _socket
import socket
from typing import Any, Iterator

import pytest


class SocketDenied(OSError):
    """A test under ``deny_sockets`` tried to use the network."""


class SocketGuard:
    """What the fixture refused, in order: ``(operation, address)``."""

    def __init__(self) -> None:
        self.attempts: list[tuple[str, Any]] = []

    def refuse(self, operation: str, address: Any) -> None:
        self.attempts.append((operation, address))
        raise SocketDenied(f"network access denied in a deterministic test: {operation} {address!r}")

    def take(self) -> list[tuple[str, Any]]:
        """Return and clear the recorded attempts (for tests of the guard itself)."""
        taken, self.attempts = self.attempts, []
        return taken


_SEND_METHODS = ("connect", "connect_ex", "sendto", "sendmsg")
_RESOLVERS = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr")


def _address(operation: str, args: tuple[Any, ...]) -> Any:
    if operation in {"connect", "connect_ex"}:
        return args[0] if args else None
    # sendto(data, [flags,] address) and sendmsg(buffers, [ancdata, [flags, [address]]]).
    return args[-1] if len(args) > 1 else None


def _refusing(guard: SocketGuard, operation: str):
    def method(_sock: Any, *args: Any) -> Any:
        guard.refuse(operation, _address(operation, args))
    return method


@pytest.fixture
def deny_sockets(monkeypatch: pytest.MonkeyPatch) -> Iterator[SocketGuard]:
    guard = SocketGuard()
    for name in _SEND_METHODS:
        monkeypatch.setattr(socket.socket, name, _refusing(guard, name))
    # ``_socket.socket`` is a builtin type whose methods cannot be replaced, so a
    # raw socket made during the test comes from a refusing subclass instead.
    raw = type("DeniedRawSocket", (_socket.socket,), {name: _refusing(guard, name) for name in _SEND_METHODS})
    monkeypatch.setattr(_socket, "socket", raw)
    for name in _RESOLVERS:
        def resolve(*args: Any, _name: str = name, **_kwargs: Any) -> Any:
            guard.refuse(_name, args[0] if args else None)
        monkeypatch.setattr(socket, name, resolve)
        monkeypatch.setattr(_socket, name, resolve)
    yield guard
    assert guard.attempts == [], f"test reached the network: {guard.attempts!r}"


__all__ = ["SocketDenied", "SocketGuard", "deny_sockets"]

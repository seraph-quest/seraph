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

``fixture_dns`` builds on ``deny_sockets`` for code that resolves hosts on
purpose, such as the site policy's ``resolve_dns=True`` checks of MCP
endpoints. It answers every ``socket.getaddrinfo`` lookup with one public
fixture address and records the host names, so the policy code still runs but
the answer never depends on the runner's resolver. A GitHub runner once
answered ``api.github.com`` with an internal address, the policy blocked the
server and a test failed with no code change (#1496). Import both fixtures::

    from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

``answer_dns(monkeypatch, {host: address})`` answers only the named hosts and
passes every other lookup on, so one test can pin a named source without
turning off the rest of the guard.

Every backend test already runs under ``tests.support.dns_guard``, which
refuses real lookups of non-local names and fails the test at teardown. These
helpers patch over it for one test.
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


# Global, so the site policy admits every named host. TEST-NET documentation
# ranges (192.0.2.0/24 and the like) would not do: ``ipaddress`` counts them as
# private and the policy blocks them.
FIXTURE_PUBLIC_ADDRESS = "93.184.216.34"


@pytest.fixture
def fixture_dns(deny_sockets: SocketGuard, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Answer ``socket.getaddrinfo`` with ``FIXTURE_PUBLIC_ADDRESS``; return the hosts looked up.

    ``deny_sockets`` stays on, so any other network use still fails the test.
    The answer is always IPv4 whatever family was asked for: it feeds policy
    checks, and nothing connects to it.
    """
    lookups: list[str] = []

    def resolve(host: Any, port: Any, *args: Any, **kwargs: Any) -> list[tuple[Any, ...]]:
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (FIXTURE_PUBLIC_ADDRESS, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return lookups


def _dns_name(host: Any) -> str | None:
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    if not isinstance(host, str):
        return None
    name = host.strip().lower()
    return name[:-1] if name.endswith(".") else name


def answer_dns(monkeypatch: pytest.MonkeyPatch, answers: dict[str, str]) -> None:
    """Answer ``socket.getaddrinfo`` for the named hosts with fixed addresses.

    Host names match case-insensitively, as text or bytes, with or without a
    trailing dot. Any other lookup goes to whatever ``getaddrinfo`` was in
    place before, normally the DNS guard in ``tests.support.dns_guard``, so an
    unlisted name still fails the test (#1496). The answer is always IPv4
    whatever family was asked for: the addresses are IPv4 fixture data.
    """
    previous = socket.getaddrinfo
    pinned = {_dns_name(name): address for name, address in answers.items()}

    def resolve(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        address = pinned.get(_dns_name(host))
        if address is not None:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port or 0))]
        return previous(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


__all__ = ["FIXTURE_PUBLIC_ADDRESS", "SocketDenied", "SocketGuard", "answer_dns", "deny_sockets", "fixture_dns"]

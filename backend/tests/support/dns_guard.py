"""Autouse guard: a backend test may not resolve a host name for real (#1496).

Registered as a pytest plugin by the root ``tests/conftest.py``, so its
function-scoped autouse fixture wraps every function-scoped fixture and the
test body. While it is active, ``socket.getaddrinfo``, ``gethostbyname``,
``gethostbyname_ex``, ``gethostbyaddr`` and ``getnameinfo`` (and their
``_socket`` originals) refuse any lookup that would reach a DNS server:

* forward lookups of names other than a literal IP address, ``localhost``, a
  ``.localhost`` name (RFC 6761: answered by the local resolver, and used by
  the local dev routes) or no host at all (a bind to every interface);
* reverse lookups (``gethostbyaddr``, ``getnameinfo`` without
  ``NI_NUMERICHOST``) of anything but a loopback address or ``localhost``.

Local servers that tests start keep working. The patch is process-wide, so
lookups on other threads and in ``loop.getaddrinfo`` executors are covered.

Without the guard a lookup reached the runner's resolver, so its answer could
change a test's result with no code change: a GitHub runner answered
``api.github.com`` with an internal address, the endpoint site policy blocked
it, and an MCP test failed 20 of 20 (#1496).

A refused lookup raises ``DNSDenied``, a ``socket.gaierror``, so product code
takes its ordinary resolution-failure path. Code that swallows the error
cannot hide it: the guard records each refusal and fails the test at
teardown. A test that needs names resolved uses ``fixture_dns`` (one public
answer for every name), ``answer_dns`` (fixed answers for named hosts) or
``deny_sockets`` (refuse all network use) from ``tests.support.network``.
Each patches over this guard for its test.

Known limits: lookups during collection (imports), in module-, class- or
session-scoped fixture setup, in child processes a test starts, in threads
still running after the test, and through a non-stdlib resolver (uvloop, which
no test uses) are not guarded.
"""
from __future__ import annotations

import _socket
import functools
import ipaddress
import socket
from typing import Any, Callable, Iterator

import pytest

_FORWARD = ("getaddrinfo", "gethostbyname", "gethostbyname_ex")
_REVERSE = ("gethostbyaddr", "getnameinfo")


class DNSDenied(socket.gaierror):
    """A test tried to resolve a host with the real resolver."""


def _host_text(host: Any) -> str | None:
    if isinstance(host, (bytes, bytearray)):
        return bytes(host).decode("ascii", "replace")
    return host if isinstance(host, str) else None


def _ip(name: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    # An IPv6 scope (fe80::1%eth0) is part of the literal; IPv4 has none.
    candidate = name.split("%", 1)[0] if ":" in name else name
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _name(host: str) -> str:
    name = host.strip().lower()
    return name[:-1] if name.endswith(".") and name != "." else name


def is_local_host(host: Any) -> bool:
    """Whether a forward lookup of ``host`` needs no DNS server."""
    if host is None:
        return True
    text = _host_text(host)
    if text is None:
        return True  # not a host name: let the real function raise its TypeError
    if text == "":
        return True
    name = _name(text)
    if name == "localhost" or name.endswith(".localhost"):
        return True
    return _ip(name) is not None


def is_local_address(host: Any) -> bool:
    """Whether a reverse lookup of ``host`` needs no DNS server."""
    text = _host_text(host)
    if text is None:
        return True
    name = _name(text)
    if name == "localhost":
        return True
    address = _ip(name)
    return address is not None and address.is_loopback


def _allowed(operation: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[bool, Any]:
    if operation == "getnameinfo":
        sockaddr = args[0] if args else kwargs.get("sockaddr")
        flags = args[1] if len(args) > 1 else kwargs.get("flags", 0)
        host = sockaddr[0] if isinstance(sockaddr, tuple) and sockaddr else sockaddr
        numeric = isinstance(flags, int) and bool(flags & socket.NI_NUMERICHOST)
        return numeric or is_local_address(host), host
    host = args[0] if args else kwargs.get("host", kwargs.get("hostname"))
    if operation == "gethostbyaddr":
        return is_local_address(host), host
    return is_local_host(host), host


def _guarded(original: Callable[..., Any], operation: str, refusals: list[tuple[str, Any]]) -> Callable[..., Any]:
    @functools.wraps(original)
    def resolve(*args: Any, **kwargs: Any) -> Any:
        allowed, host = _allowed(operation, args, kwargs)
        if allowed:
            return original(*args, **kwargs)
        refusals.append((operation, host))
        raise DNSDenied(socket.EAI_NONAME, f"real DNS lookup refused in a test: {operation} {host!r} (#1496)")
    return resolve


@pytest.fixture(autouse=True)
def _deny_real_dns() -> Iterator[list[tuple[str, Any]]]:
    """The refusals so far; a test of the guard itself may clear the list."""
    refusals: list[tuple[str, Any]] = []
    with pytest.MonkeyPatch.context() as patcher:
        for module in (socket, _socket):
            for name in _FORWARD + _REVERSE:
                patcher.setattr(module, name, _guarded(getattr(module, name), name, refusals))
        yield refusals
    assert not refusals, (
        f"test resolved host names with the real resolver: {refusals!r}. "
        "Use fixture_dns, answer_dns or deny_sockets from tests.support.network (#1496)."
    )


__all__ = ["DNSDenied", "is_local_address", "is_local_host"]

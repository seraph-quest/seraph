"""Autouse guard: a backend test may not resolve a host name for real (#1496).

Registered as a pytest plugin by the root ``tests/conftest.py``, so its
autouse fixture wraps every conftest and test fixture. For the whole test,
``socket.getaddrinfo``, ``gethostbyname``, ``gethostbyname_ex`` and
``gethostbyaddr`` (and their ``_socket`` originals) refuse any name that is
not local. Local means a literal IP address, ``localhost``, a ``.localhost``
name or no host at all (a bind to every interface). Local servers that tests
start keep working.

Without the guard a lookup reached the runner's resolver, so its answer could
change a test's result with no code change: a GitHub runner answered
``api.github.com`` with an internal address, the endpoint site policy blocked
it, and an MCP test failed 20 of 20 (#1496).

A refused lookup raises ``DNSDenied``, a ``socket.gaierror``, so product code
takes its ordinary resolution-failure path. Code that swallows the error
cannot hide it: the guard records each refusal and fails the test at
teardown. A test that needs names resolved uses ``fixture_dns`` (fixture
answers) or ``deny_sockets`` (refuse all network use) from
``tests.support.network``. Both patch over this guard for their test.
"""
from __future__ import annotations

import _socket
import ipaddress
import socket
from typing import Any, Callable, Iterator

import pytest

_RESOLVERS = ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr")


class DNSDenied(socket.gaierror):
    """A test tried to resolve a non-local host name with the real resolver."""


def is_local_host(host: Any) -> bool:
    """Whether resolving ``host`` needs no DNS server."""
    if host is None:
        return True
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    name = str(host).strip().rstrip(".").lower()
    if name in {"", "localhost"} or name.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(name.split("%", 1)[0])
    except ValueError:
        return False
    return True


def _guarded(original: Callable[..., Any], operation: str, refusals: list[tuple[str, Any]]) -> Callable[..., Any]:
    def resolve(*args: Any, **kwargs: Any) -> Any:
        host = args[0] if args else kwargs.get("host", kwargs.get("hostname"))
        if is_local_host(host):
            return original(*args, **kwargs)
        refusals.append((operation, host))
        raise DNSDenied(socket.EAI_NONAME, f"real DNS lookup refused in a test: {operation} {host!r} (#1496)")
    return resolve


@pytest.fixture(autouse=True)
def _deny_real_dns() -> Iterator[list[tuple[str, Any]]]:
    refusals: list[tuple[str, Any]] = []
    with pytest.MonkeyPatch.context() as patcher:
        for module in (socket, _socket):
            for name in _RESOLVERS:
                patcher.setattr(module, name, _guarded(getattr(module, name), name, refusals))
        yield refusals
    assert not refusals, (
        f"test resolved host names with the real resolver: {refusals!r}. "
        "Use fixture_dns or deny_sockets from tests.support.network (#1496)."
    )


__all__ = ["DNSDenied", "is_local_host"]

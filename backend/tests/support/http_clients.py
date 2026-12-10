"""Stand-ins for ``httpx.AsyncClient`` that stay real subclasses of it.

Fixtures replace ``httpx.AsyncClient`` so that no request leaves the test. A plain function in its place breaks any
module that subclasses ``httpx.AsyncClient`` while it is imported under the patch (openai does, through litellm):
``class X(function)`` fails with "function() argument 'code' must be code". These keep the class a class.
"""
from __future__ import annotations

from typing import Callable

import httpx


def client_with_transport(make_transport: Callable[[], httpx.AsyncBaseTransport | httpx.BaseTransport], *,
                                base: type | None = None, replace: bool = False,
                                check: Callable[[dict], None] | None = None) -> type:
    """A subclass of ``base`` (``httpx.AsyncClient`` by default; ``httpx.Client`` works too) whose clients use
    ``make_transport()``: when the caller passes none, or always with ``replace``. ``check`` sees the caller's
    keyword arguments first. Subclasses of the result are intercepted the same way."""
    real = httpx.AsyncClient if base is None else base

    class InterceptedClient(real):  # type: ignore[valid-type, misc]
        _intercepted_client_base = getattr(real, "_intercepted_client_base", real)

        def __init__(self, *args, **kwargs):
            if check is not None:
                check(kwargs)
            if replace or kwargs.get("transport") is None:
                kwargs["transport"] = make_transport()
            super().__init__(*args, **kwargs)

    return InterceptedClient


def wrapped_client_class(cls: type) -> type:
    """The client class a stand-in wraps (``cls`` itself when it is no stand-in). ``type(httpx.AsyncClient())``
    under a fixture is the stand-in; under the old function stand-ins it was the real class. A subclass of a
    stand-in unwraps to the same httpx class."""
    return getattr(cls, "_intercepted_client_base", cls)


# The usual case; the same function serves httpx.Client with base=httpx.Client.
async_client_with_transport = client_with_transport


def forbidden_async_client(message: str, *, outcome: bool = False) -> type[httpx.AsyncClient]:
    """``httpx.AsyncClient`` that fails the test as soon as anything builds a client: with ``AssertionError``,
    or with ``pytest.fail`` when ``outcome`` (which no ``except Exception`` in the code under test can catch)."""

    class ForbiddenAsyncClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            if outcome:
                import pytest
                pytest.fail(message)
            raise AssertionError(message)

    return ForbiddenAsyncClient


def no_caller_transport(kwargs: dict) -> None:
    """A ``check`` for stand-ins that always supply the transport: the code under test must not bring its own."""
    assert "transport" not in kwargs, "the code under test chose its own transport"

"""Stand-ins for ``httpx.AsyncClient`` that stay real subclasses of it.

Fixtures replace ``httpx.AsyncClient`` so that no request leaves the test. A plain function in its place breaks any
module that subclasses ``httpx.AsyncClient`` while it is imported under the patch (openai does, through litellm):
``class X(function)`` fails with "function() argument 'code' must be code". These keep the class a class.
"""
from __future__ import annotations

from typing import Callable

import httpx


def async_client_with_transport(make_transport: Callable[[], httpx.AsyncBaseTransport | httpx.BaseTransport], *,
                                base: type | None = None, replace: bool = False,
                                check: Callable[[dict], None] | None = None) -> type:
    """A subclass of ``base`` (``httpx.AsyncClient`` by default; ``httpx.Client`` works too) whose clients use
    ``make_transport()``: when the caller passes none, or always with ``replace``. ``check`` sees the caller's
    keyword arguments first. Subclasses of the result are intercepted the same way."""
    real = httpx.AsyncClient if base is None else base

    class InterceptedClient(real):  # type: ignore[valid-type, misc]
        def __init__(self, *args, **kwargs):
            if check is not None:
                check(kwargs)
            if replace or kwargs.get("transport") is None:
                kwargs["transport"] = make_transport()
            super().__init__(*args, **kwargs)

    return InterceptedClient


def forbidden_async_client(message: str) -> type[httpx.AsyncClient]:
    """``httpx.AsyncClient`` that fails the test as soon as anything builds a client."""

    class ForbiddenAsyncClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            raise AssertionError(message)

    return ForbiddenAsyncClient

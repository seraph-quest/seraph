"""Safe lifecycle wrapper around mcpadapt's MCPAdapt for MCP client connections (#1562).

``smolagents.MCPClient.__init__`` connects and lists tools inside ``__init__``.
If either step fails (for example a timeout, 401, or connection refusal), the
caller never receives an instance to disconnect, leaving ``mcpadapt``'s adapter
thread, asyncio loop, and MCP session alive.

``ManagedMCPClient`` constructs ``MCPAdapt`` first, runs ``start()`` and
``tools()`` inside a ``try`` block, and guarantees idempotent teardown on any
failure. It keeps ``self._adapter`` so callers inspecting adapter sessions (such
as ``MCPManager``'s output-guard binding and schema retention) keep working.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from types import TracebackType
from typing import Any

logger = logging.getLogger(__name__)
_DISCONNECT_JOIN_TIMEOUT_SECONDS = 10.0


def _cancel_loop_tasks(loop: asyncio.AbstractEventLoop) -> None:
    for task in asyncio.all_tasks(loop):
        if not task.done():
            task.cancel()


class ManagedMCPClient:
    """Connects to an MCP server via ``MCPAdapt`` with guaranteed cleanup on failure."""

    def __init__(
        self,
        server_parameters: Any,
        adapter_kwargs: dict[str, Any] | None = None,
        structured_output: bool = False,
    ) -> None:
        try:
            from mcpadapt.core import MCPAdapt
            from mcpadapt.smolagents_adapter import SmolAgentsAdapter
        except ModuleNotFoundError as exc:
            raise ModuleNotFoundError(
                "Please install 'mcp' extra to use ManagedMCPClient: `pip install 'smolagents[mcp]'`"
            ) from exc

        params = dict(server_parameters) if isinstance(server_parameters, dict) else server_parameters
        if isinstance(params, dict):
            transport = params.get("transport")
            if transport is None:
                transport = "streamable-http"
                params["transport"] = transport
            if transport not in {"sse", "streamable-http"}:
                raise ValueError(
                    f"Unsupported transport: {transport}. Supported transports are 'streamable-http' and 'sse'."
                )

        kwargs = dict(adapter_kwargs) if adapter_kwargs else {}
        self._adapter = MCPAdapt(
            params,
            SmolAgentsAdapter(structured_output=structured_output),
            **kwargs,
        )
        self._tools: list[Any] | None = None
        self._closed = False
        self._lock = threading.Lock()
        try:
            self.connect()
        except BaseException:
            try:
                self.disconnect()
            except Exception:
                # Preserve the original connect/list_tools error.
                pass
            raise

    def connect(self) -> list[Any]:
        """Start the adapter thread, initialize the MCP session, and list tools."""
        self._adapter.start()
        self._tools = self._adapter.tools()
        return self._tools

    def get_tools(self) -> list[Any]:
        """Return the tools discovered during connect."""
        if self._tools is None:
            raise ValueError(
                "Couldn't retrieve tools from MCP server, run `client.connect()` first before accessing tools"
            )
        return self._tools

    def disconnect(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        exc_traceback: TracebackType | None = None,
    ) -> None:
        """Idempotently cancel the adapter task, join its thread, and close its loop."""
        del exc_type, exc_value, exc_traceback
        with self._lock:
            if self._closed:
                return
            self._closed = True
        adapter = self._adapter
        thread = getattr(adapter, "thread", None)
        loop = getattr(adapter, "loop", None)

        if thread is not None and thread.ident is not None:
            is_self_thread = threading.current_thread() is thread
            if loop is not None and not loop.is_closed():
                # Wait briefly if the thread just started and has not created setup() yet.
                if getattr(adapter, "task", None) is None and thread.is_alive() and not is_self_thread:
                    for _ in range(50):
                        if getattr(adapter, "task", None) is not None or not thread.is_alive():
                            break
                        thread.join(timeout=0.01)
                task = getattr(adapter, "task", None)
                if task is not None and not task.done():
                    try:
                        loop.call_soon_threadsafe(task.cancel)
                    except RuntimeError:
                        pass
                elif thread.is_alive():
                    try:
                        loop.call_soon_threadsafe(_cancel_loop_tasks, loop)
                    except RuntimeError:
                        pass
            if not is_self_thread:
                thread.join(timeout=_DISCONNECT_JOIN_TIMEOUT_SECONDS)
                if thread.is_alive():
                    logger.warning(
                        "ManagedMCPClient adapter thread %r did not exit within %.1fs",
                        thread.name,
                        _DISCONNECT_JOIN_TIMEOUT_SECONDS,
                    )

        if loop is not None and not loop.is_closed() and (thread is None or not thread.is_alive()):
            try:
                loop.close()
            except RuntimeError:
                pass

    def __enter__(self) -> list[Any]:
        return self.get_tools()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: TracebackType | None,
    ) -> None:
        self.disconnect(exc_type, exc_value, exc_traceback)

"""#1562 regression: real ManagedMCPClient + MCPAdapt thread cleanup on failure.

Uses a deterministic stub ``mcpadapt.core.mcptools`` context manager (zero
sockets, zero sleeps) so the real ``MCPAdapt`` worker thread, asyncio loop, and
session teardown run on every failure path across all three call sites:
1. ``ManagedMCPClient`` directly (401 on list_tools, ConnectionError on
   list_tools, connect timeout, invalid transport).
2. ``MCPManager.connect`` (401, ConnectionError, post-connect error).
3. ``POST /api/mcp/servers/{name}/test`` (401 -> 200 auth_failed,
   ConnectionError -> 502 connection_failed).
4. ``_test_extension_mcp_connector`` (401 -> auth_failed,
   ConnectionError -> connection_failed).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.audit.repository import audit_repository
from src.tools.mcp_client import ManagedMCPClient
from src.tools.mcp_manager import MCPManager
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("fixture_dns")


class _StubSession:
    def __init__(self, *, list_tools_error: BaseException | None = None) -> None:
        self._list_tools_error = list_tools_error
        self.list_tools_calls = 0

    async def list_tools(self):
        self.list_tools_calls += 1
        if self._list_tools_error is not None:
            raise self._list_tools_error
        return SimpleNamespace(tools=[])


def _make_mcptools_stub(
    *,
    list_tools_error: BaseException | None = None,
    block_connect: bool = False,
    entered_event: threading.Event | None = None,
):
    state = {"entered": False, "exited": False, "cancelled": False, "session": None}

    @asynccontextmanager
    async def stub_mcptools(_params, _timeout):
        state["entered"] = True
        if entered_event is not None:
            entered_event.set()
        session = _StubSession(list_tools_error=list_tools_error)
        state["session"] = session
        try:
            if block_connect:
                await asyncio.Event().wait()
            yield (session, [])
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        finally:
            state["exited"] = True

    return stub_mcptools, state


def _adapter_threads_alive(before_ids: set[int]) -> list[threading.Thread]:
    return [
        thread
        for thread in threading.enumerate()
        if thread.ident is not None
        and thread.ident not in before_ids
        and thread.is_alive()
        and "_run_loop" in thread.name
    ]


def _assert_clean_teardown(before_ids: set[int], state: dict, adapters: list) -> None:
    assert state["entered"] is True
    assert state["exited"] is True
    assert adapters, "expected MCPAdapt to be constructed"
    for adapter in adapters:
        assert not adapter.thread.is_alive()
        assert adapter.loop.is_closed()
    assert _adapter_threads_alive(before_ids) == []


def _record_adapters():
    from mcpadapt.core import MCPAdapt

    adapters: list[MCPAdapt] = []
    orig_init = MCPAdapt.__init__

    def tracking_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        adapters.append(self)

    return tracking_init, adapters


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("HTTP 401 Unauthorized"),
        ConnectionError("connection refused"),
    ],
)
def test_managed_mcp_client_cleans_up_thread_loop_and_session_when_list_tools_fails(error):
    from mcpadapt.core import MCPAdapt

    before_ids = {t.ident for t in threading.enumerate() if t.ident is not None}
    stub_mcptools, state = _make_mcptools_stub(list_tools_error=error)
    tracking_init, adapters = _record_adapters()

    with (
        patch("mcpadapt.core.mcptools", stub_mcptools),
        patch.object(MCPAdapt, "__init__", tracking_init),
    ):
        with pytest.raises(type(error), match=str(error)):
            ManagedMCPClient({"url": "https://mcp.example.com/mcp", "transport": "streamable-http"})

    _assert_clean_teardown(before_ids, state, adapters)


def test_managed_mcp_client_cleans_up_thread_loop_and_session_on_start_timeout():
    from mcpadapt.core import MCPAdapt

    before_ids = {t.ident for t in threading.enumerate() if t.ident is not None}
    entered_event = threading.Event()
    stub_mcptools, state = _make_mcptools_stub(block_connect=True, entered_event=entered_event)
    tracking_init, adapters = _record_adapters()

    def immediate_timeout(timeout=None):
        del timeout
        assert entered_event.wait(timeout=5.0), "stub mcptools never started"
        return False

    orig_init = MCPAdapt.__init__

    def tracking_init_with_timeout(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self.ready.wait = immediate_timeout  # type: ignore[method-assign]
        adapters.append(self)

    with (
        patch("mcpadapt.core.mcptools", stub_mcptools),
        patch.object(MCPAdapt, "__init__", tracking_init_with_timeout),
    ):
        with pytest.raises(TimeoutError, match="Couldn't connect"):
            ManagedMCPClient({"url": "https://mcp.example.com/mcp", "transport": "streamable-http"})

    assert state["cancelled"] is True
    _assert_clean_teardown(before_ids, state, adapters)


def test_managed_mcp_client_rejects_invalid_transport_without_allocating_adapter():
    before_ids = {t.ident for t in threading.enumerate() if t.ident is not None}
    with patch("mcpadapt.core.MCPAdapt") as mock_adapt:
        with pytest.raises(ValueError, match="Unsupported transport"):
            ManagedMCPClient({"url": "https://mcp.example.com/mcp", "transport": "ftp"})
        mock_adapt.assert_not_called()
    assert _adapter_threads_alive(before_ids) == []


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_outcome"),
    [
        (RuntimeError("HTTP 401 Unauthorized"), "auth_required", "auth_required"),
        (ConnectionError("connection refused"), "error", "failed"),
    ],
)
def test_mcp_manager_connect_cleans_up_on_list_tools_failure(
    error, expected_status, expected_outcome
):
    from mcpadapt.core import MCPAdapt

    before_ids = {t.ident for t in threading.enumerate() if t.ident is not None}
    stub_mcptools, state = _make_mcptools_stub(list_tools_error=error)
    tracking_init, adapters = _record_adapters()
    events: list[tuple[str, str]] = []
    manager = MCPManager()
    manager._config["srv"] = {"url": "https://mcp.example.com/mcp", "enabled": True}

    with (
        patch("mcpadapt.core.mcptools", stub_mcptools),
        patch.object(MCPAdapt, "__init__", tracking_init),
        patch("src.runtime_plugins.external_adapters.evaluate", return_value=None),
        patch(
            "src.tools.mcp_manager.log_integration_event_sync",
            side_effect=lambda **ev: events.append((ev["name"], ev["outcome"])),
        ),
        patch.object(manager, "endpoint_policy_issues", return_value=[]),
    ):
        manager.connect("srv", "https://mcp.example.com/mcp")

    _assert_clean_teardown(before_ids, state, adapters)
    assert "srv" not in manager._clients
    assert manager._status["srv"]["status"] == expected_status
    assert events == [("srv", expected_outcome)]


def test_mcp_manager_connect_disconnects_if_post_connect_setup_fails():
    from mcpadapt.core import MCPAdapt

    before_ids = {t.ident for t in threading.enumerate() if t.ident is not None}
    stub_mcptools, state = _make_mcptools_stub()
    tracking_init, adapters = _record_adapters()
    manager = MCPManager()
    manager._config["srv"] = {"url": "https://mcp.example.com/mcp", "enabled": True}

    with (
        patch("mcpadapt.core.mcptools", stub_mcptools),
        patch.object(MCPAdapt, "__init__", tracking_init),
        patch("src.runtime_plugins.external_adapters.evaluate", return_value=None),
        patch("src.tools.mcp_manager.log_integration_event_sync"),
        patch.object(manager, "endpoint_policy_issues", return_value=[]),
        patch.object(manager, "_build_source_context", side_effect=RuntimeError("context setup boom")),
    ):
        manager.connect("srv", "https://mcp.example.com/mcp")

    _assert_clean_teardown(before_ids, state, adapters)
    assert "srv" not in manager._clients
    assert "srv" not in manager._task_output_guards
    assert manager._status["srv"]["status"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_http", "expected_status"),
    [
        (RuntimeError("HTTP 401 Unauthorized"), 200, "auth_failed"),
        (ConnectionError("connection refused"), 502, "connection_failed"),
    ],
)
async def test_mcp_test_endpoint_cleans_up_on_list_tools_failure(
    async_db, client, error, expected_http, expected_status
):
    from mcpadapt.core import MCPAdapt

    before_ids = {t.ident for t in threading.enumerate() if t.ident is not None}
    stub_mcptools, state = _make_mcptools_stub(list_tools_error=error)
    tracking_init, adapters = _record_adapters()

    with (
        patch("mcpadapt.core.mcptools", stub_mcptools),
        patch.object(MCPAdapt, "__init__", tracking_init),
        patch("src.api.mcp.mcp_manager") as mock_mgr,
    ):
        mock_mgr._config = {"gh": {"url": "http://gh/mcp", "headers": None}}
        mock_mgr.endpoint_policy_issues.return_value = []
        mock_mgr.resolve_headers.return_value = (None, [], [], [])
        resp = await client.post("/api/mcp/servers/gh/test")

    _assert_clean_teardown(before_ids, state, adapters)
    assert resp.status_code == expected_http
    if expected_http == 200:
        assert resp.json()["status"] == expected_status
    events = await audit_repository.list_events(limit=10)
    assert any(
        event["event_type"] == "integration_failed"
        and event["tool_name"] == "mcp_test:gh"
        and event["details"]["status"] == expected_status
        for event in events
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (RuntimeError("HTTP 401 Unauthorized"), "auth_failed"),
        (ConnectionError("connection refused"), "connection_failed"),
    ],
)
async def test_extension_connector_test_cleans_up_on_list_tools_failure(
    async_db, error, expected_status
):
    from mcpadapt.core import MCPAdapt
    from src.api.extensions import _test_extension_mcp_connector

    before_ids = {t.ident for t in threading.enumerate() if t.ident is not None}
    stub_mcptools, state = _make_mcptools_stub(list_tools_error=error)
    tracking_init, adapters = _record_adapters()
    connector = {
        "name": "ext-gh",
        "extension_id": "seraph.test-ext",
        "reference": "mcp/github.json",
        "health": {"supports_test": True},
    }

    with (
        patch("mcpadapt.core.mcptools", stub_mcptools),
        patch.object(MCPAdapt, "__init__", tracking_init),
        patch("src.runtime_plugins.external_adapters.require_http"),
        patch("src.api.extensions.mcp_manager") as mock_mgr,
    ):
        mock_mgr._config = {"ext-gh": {"url": "http://gh/mcp", "enabled": True, "headers": None}}
        mock_mgr._check_unresolved_vars.return_value = []
        result = await _test_extension_mcp_connector(connector)

    _assert_clean_teardown(before_ids, state, adapters)
    assert result["status"] == expected_status
    events = await audit_repository.list_events(limit=10)
    assert any(
        event["event_type"] == "integration_failed"
        and event["tool_name"] == "extension_connector_test:ext-gh"
        and event["details"]["status"] == expected_status
        for event in events
    )

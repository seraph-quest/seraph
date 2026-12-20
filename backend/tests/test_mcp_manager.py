"""Tests for MCP manager (src/tools/mcp_manager.py)."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.audit.repository import audit_repository
from src.tools.mcp_manager import MCPManager
from src.utils.background import drain_tracked_tasks
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401 - fixtures

# Every test here reaches the database (#1222). Endpoint policy checks in
# connect, add_server and update_server resolve DNS; fixture_dns answers them
# with a public address (#1496). It is set up before db, so its deny_sockets
# check of attempts runs after db teardown and covers it too. Private
# endpoints in these tests are literal addresses or blocked names such as
# localhost, refused before any lookup.
pytestmark = pytest.mark.usefixtures("fixture_dns", "db")


@pytest.mark.parametrize("case", ["valid", "missing", "malformed", "duplicate", "sanitized_collision", "sanitized_name", "cross_session", "unguarded", "unsafe_schema", "oversized_schema", "missing_output_schema", "open_input", "unbounded_input", "reference_input"])
def test_stock_discovery_output_schema_is_exact_closed_and_detached(case):
    from types import SimpleNamespace
    from mcp.types import Tool
    schema = {"type": "object", "properties": {"value": {"type": "string", "maxLength": 128}},
        "required": ["value"], "additionalProperties": False}
    input_schema = {"type": "object", "properties": {"query": {"type": "string", "maxLength": 128}},
        "required": ["query"], "additionalProperties": False}
    original = Tool(name="repo_read", inputSchema=input_schema, outputSchema=schema)
    adapted = SimpleNamespace(name="repo_read", output_type="string", forward=lambda: '{"value":"literal"}')
    cache = [[original]]
    tools, sessions = [adapted], [object()]
    if case == "missing":
        cache = None
    elif case == "malformed":
        cache = [[{"name": "repo_read", "outputSchema": schema}]]
    elif case == "duplicate":
        cache[0].append(original.model_copy())
        tools.append(SimpleNamespace(name="repo_read", output_type="string"))
    elif case == "sanitized_collision":
        cache[0].append(original.model_copy(update={"name": "repo-read"}))
        tools.append(SimpleNamespace(name="repo_read", output_type="string"))
    elif case == "sanitized_name":
        original.name = "repo-read"
    elif case == "cross_session":
        sessions.append(object())
        cache.append([original])
    elif case == "unsafe_schema":
        original.outputSchema = {"type": "object", "$ref": "https://unowned.invalid/schema"}
    elif case == "oversized_schema":
        original.outputSchema["properties"]["value"]["maxLength"] = 1000000
    elif case == "missing_output_schema":
        original.outputSchema = None
    elif case == "open_input":
        original.inputSchema["additionalProperties"] = True
    elif case == "unbounded_input":
        original.inputSchema["properties"]["query"].pop("maxLength")
    elif case == "reference_input":
        original.inputSchema = {"$ref": "https://unowned.invalid/schema"}
    client = SimpleNamespace(_adapter=SimpleNamespace(sessions=sessions, mcp_tools=cache))
    MCPManager._retain_advertised_task_schemas(client, tools, guarded_session=case != "unguarded")
    assert adapted.output_type == "string" and adapted.forward() == '{"value":"literal"}'
    if case == "valid":
        assert adapted.output_schema == schema and adapted.seraph_task_schema_block_reason is None
        assert adapted.seraph_advertised_input_schema == input_schema
        original.inputSchema["properties"]["query"]["maxLength"] = 1
        assert adapted.seraph_advertised_input_schema["properties"]["query"]["maxLength"] == 128
        original.outputSchema["properties"]["value"]["maxLength"] = 1
        assert adapted.output_schema["properties"]["value"]["maxLength"] == 128
    else:
        assert adapted.output_schema is None and adapted.seraph_task_schema_block_reason.startswith("mcp_task_advertised_")


class TestMCPManager:
    def test_empty_init(self):
        mgr = MCPManager()
        assert mgr.get_tools() == []
        assert mgr._clients == {}
        assert mgr._tools == {}

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_success(self, MockMCPClient):
        mock_client = MagicMock()
        tool = MagicMock()
        tool.name = "mcp_fetch_repo"
        mock_client.get_tools.return_value = [tool]
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr.connect("things", "http://things.example/mcp")
        assert len(mgr.get_tools()) == 1
        assert "things" in mgr._clients
        connected_tool = mgr.get_tools()[0]
        assert connected_tool.seraph_source_context["server_name"] == "things"
        assert connected_tool.seraph_source_context["authenticated_source"] is False
        approval_context = connected_tool.get_approval_context({})
        assert approval_context["execution_boundaries"] == ["external_mcp"]

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_authenticated_server_instruments_tool_context(self, MockMCPClient, fixture_dns):
        mock_client = MagicMock()
        tool = MagicMock()
        tool.name = "mcp_list_issues"
        mock_client.get_tools.return_value = [tool]
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr._config["github"] = {
            "auth_hint": "OAuth required",
            "source": "extension",
            "extension_id": "seraph.github-pack",
            "extension_reference": "mcp/github.json",
            "extension_display_name": "GitHub Pack",
        }
        mgr.connect(
            "github",
            "https://api.github.com/mcp",
            headers={"Authorization": "Bearer token"},
        )

        assert fixture_dns == ["api.github.com"]
        connected_tool = mgr.get_tools()[0]
        assert connected_tool.seraph_source_context["server_name"] == "github"
        assert connected_tool.seraph_source_context["authenticated_source"] is True
        assert connected_tool.seraph_source_context["source"] == "extension"
        approval_context = connected_tool.get_approval_context({})
        assert approval_context["authenticated_source"] is True
        assert approval_context["execution_boundaries"] == [
            "external_mcp",
            "authenticated_external_source",
        ]
        call_summary, call_details = connected_tool.get_audit_call_payload({"query": "issues"})
        assert "github" in call_summary
        assert call_details["source_context"]["authenticated_source"] is True

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_failure(self, MockMCPClient):
        MockMCPClient.side_effect = ConnectionError("refused")

        mgr = MCPManager()
        mgr.connect("things", "http://bad-url/mcp")
        assert mgr.get_tools() == []
        assert "things" not in mgr._clients

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_multiple_servers(self, MockMCPClient):
        mock_client_a = MagicMock()
        mock_client_a.get_tools.return_value = [MagicMock(name="tool_a")]
        mock_client_b = MagicMock()
        mock_client_b.get_tools.return_value = [MagicMock(name="tool_b1"), MagicMock(name="tool_b2")]
        MockMCPClient.side_effect = [mock_client_a, mock_client_b]

        mgr = MCPManager()
        mgr.connect("things", "http://things:9100/mcp")
        mgr.connect("github", "http://github:8090/mcp")
        assert len(mgr.get_tools()) == 3
        assert len(mgr.get_server_tools("things")) == 1
        assert len(mgr.get_server_tools("github")) == 2

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_disconnect_one_server(self, MockMCPClient):
        mock_client_a = MagicMock()
        mock_client_a.get_tools.return_value = [MagicMock(name="tool_a")]
        mock_client_b = MagicMock()
        mock_client_b.get_tools.return_value = [MagicMock(name="tool_b")]
        MockMCPClient.side_effect = [mock_client_a, mock_client_b]

        mgr = MCPManager()
        mgr.connect("things", "http://things:9100/mcp")
        mgr.connect("github", "http://github:8090/mcp")
        mgr.disconnect("things")

        assert len(mgr.get_tools()) == 1
        assert mgr.get_server_tools("things") == []
        assert len(mgr.get_server_tools("github")) == 1
        mock_client_a.disconnect.assert_called_once()
        mock_client_b.disconnect.assert_not_called()

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_disconnect_all(self, MockMCPClient):
        mock_client_a = MagicMock()
        mock_client_a.get_tools.return_value = [MagicMock()]
        mock_client_b = MagicMock()
        mock_client_b.get_tools.return_value = [MagicMock()]
        MockMCPClient.side_effect = [mock_client_a, mock_client_b]

        mgr = MCPManager()
        mgr.connect("things", "http://things:9100/mcp")
        mgr.connect("github", "http://github:8090/mcp")
        mgr.disconnect_all()

        assert mgr.get_tools() == []
        assert mgr._clients == {}
        mock_client_a.disconnect.assert_called_once()
        mock_client_b.disconnect.assert_called_once()

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_get_tools_merges_all(self, MockMCPClient):
        tool1 = MagicMock(name="t1")
        tool2 = MagicMock(name="t2")
        tool3 = MagicMock(name="t3")

        mock_client_a = MagicMock()
        mock_client_a.get_tools.return_value = [tool1]
        mock_client_b = MagicMock()
        mock_client_b.get_tools.return_value = [tool2, tool3]
        MockMCPClient.side_effect = [mock_client_a, mock_client_b]

        mgr = MCPManager()
        mgr.connect("a", "http://a/mcp")
        mgr.connect("b", "http://b/mcp")

        merged = mgr.get_tools()
        assert merged == [tool1, tool2, tool3]

    def test_get_tools_without_connect(self):
        mgr = MCPManager()
        assert mgr.get_tools() == []

    def test_get_server_tools_unknown(self):
        mgr = MCPManager()
        assert mgr.get_server_tools("nonexistent") == []

    def test_disconnect_unknown_server(self):
        mgr = MCPManager()
        # Should not raise
        mgr.disconnect("nonexistent")

    def test_resolve_env_vars(self, monkeypatch):
        mgr = MCPManager()
        monkeypatch.setenv("TEST_TOKEN_XYZ", "my-secret")
        assert mgr._resolve_env_vars("Bearer ${TEST_TOKEN_XYZ}") == "Bearer my-secret"

    def test_resolve_env_vars_missing_kept(self):
        mgr = MCPManager()
        result = mgr._resolve_env_vars("Bearer ${NONEXISTENT_VAR_12345}")
        assert result == "Bearer ${NONEXISTENT_VAR_12345}"

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_with_headers(self, MockMCPClient, monkeypatch):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = []
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        monkeypatch.setenv("TEST_GH_TOKEN", "ghp_abc123")
        mgr.connect("github", "http://example.com/mcp",
                    headers={"Authorization": "Bearer ${TEST_GH_TOKEN}"})

        call_args = MockMCPClient.call_args
        params = call_args[0][0]
        assert params["headers"]["Authorization"] == "Bearer ghp_abc123"

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_without_headers(self, MockMCPClient):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = []
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr.connect("http-request", "http://http-request.example/mcp")

        call_args = MockMCPClient.call_args
        params = call_args[0][0]
        assert "headers" not in params

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_blocks_private_network_endpoint(self, MockMCPClient):
        mgr = MCPManager()

        mgr.connect("local", "http://127.0.0.1:9200/mcp")

        assert mgr.get_tools() == []
        assert "local" not in mgr._clients
        assert mgr._status["local"]["status"] == "blocked"
        assert "internal_private" in mgr._status["local"]["error"]
        MockMCPClient.assert_not_called()

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_load_config_passes_headers(self, MockMCPClient, tmp_path, monkeypatch):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = []
        MockMCPClient.return_value = mock_client

        config_file = tmp_path / "mcp-servers.json"
        config_file.write_text('{"mcpServers": {"gh": {"url": "http://gh/mcp", "enabled": true, "headers": {"Authorization": "Bearer ${TEST_LH_TOKEN}"}}}}')

        monkeypatch.setenv("TEST_LH_TOKEN", "tok_xyz")
        mgr = MCPManager()
        mgr.load_config(str(config_file))

        call_args = MockMCPClient.call_args
        params = call_args[0][0]
        assert params["headers"]["Authorization"] == "Bearer tok_xyz"

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_add_server_with_headers(self, MockMCPClient, tmp_path):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = []
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr._config_path = str(tmp_path / "mcp-servers.json")
        mgr.add_server("gh", "http://gh/mcp", headers={"X-Key": "val"}, enabled=True)

        assert mgr._config["gh"]["headers"] == {"X-Key": "val"}
        call_args = MockMCPClient.call_args
        params = call_args[0][0]
        assert params["headers"]["X-Key"] == "val"

    def test_add_server_blocks_private_network_endpoint(self, tmp_path):
        mgr = MCPManager()
        mgr._config_path = str(tmp_path / "mcp-servers.json")

        with pytest.raises(ValueError, match="internal_private"):
            mgr.add_server("local", "http://localhost:9200/mcp", enabled=True)

        assert "local" not in mgr._config

    def test_update_server_blocks_private_network_endpoint(self, tmp_path):
        mgr = MCPManager()
        mgr._config_path = str(tmp_path / "mcp-servers.json")
        mgr._config["gh"] = {"url": "https://example.com/mcp", "enabled": True}

        with pytest.raises(ValueError, match="internal_private"):
            mgr.update_server("gh", url="http://169.254.169.254/latest/meta-data")

        assert mgr._config["gh"]["url"] == "https://example.com/mcp"

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_get_config_includes_has_headers(self, MockMCPClient):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = []
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr._config["gh"] = {"url": "http://gh/mcp", "enabled": True, "headers": {"Authorization": "Bearer tok"}}
        mgr._config["plain"] = {"url": "http://plain/mcp", "enabled": True}

        configs = mgr.get_config()
        gh_entry = next(c for c in configs if c["name"] == "gh")
        plain_entry = next(c for c in configs if c["name"] == "plain")
        assert gh_entry.get("has_headers") is True
        assert plain_entry.get("has_headers") is False

    # --- Status tracking tests ---

    def test_flatten_exception_text_simple(self):
        mgr = MCPManager()
        exc = Exception("something broke")
        assert "something broke" in mgr._flatten_exception_text(exc)

    def test_flatten_exception_text_group(self):
        mgr = MCPManager()
        inner = Exception("401 Unauthorized")
        group = ExceptionGroup("task group error", [inner])
        text = mgr._flatten_exception_text(group)
        assert "401" in text
        assert "unauthorized" in text

    def test_check_unresolved_vars_returns_missing(self):
        mgr = MCPManager()
        missing = mgr._check_unresolved_vars({"Authorization": "Bearer ${MY_TOKEN}"})
        assert missing == ["MY_TOKEN"]

    def test_check_unresolved_vars_returns_empty_when_resolved(self, monkeypatch):
        monkeypatch.setenv("TEST_RESOLVED_VAR", "value")
        mgr = MCPManager()
        missing = mgr._check_unresolved_vars({"Authorization": "Bearer ${TEST_RESOLVED_VAR}"})
        assert missing == []

    def test_check_unresolved_vars_no_headers(self):
        mgr = MCPManager()
        assert mgr._check_unresolved_vars(None) == []

    @patch("src.tools.mcp_manager.vault_repository.exists", new_callable=AsyncMock)
    def test_check_missing_vault_secrets_returns_missing(self, mock_exists):
        mock_exists.return_value = False

        mgr = MCPManager()
        missing = mgr._check_missing_vault_secrets({"Authorization": "Bearer ${vault:mcp.server.gh.bearer_token}"})

        assert missing == ["mcp.server.gh.bearer_token"]

    @patch("src.tools.mcp_manager.vault_repository.exists", new_callable=AsyncMock)
    def test_check_missing_vault_secrets_resolves_env_backed_vault_placeholders(self, mock_exists, monkeypatch):
        mock_exists.return_value = False

        monkeypatch.setenv("MCP_TOKEN_REF", "${vault:mcp.server.gh.bearer_token}")
        mgr = MCPManager()
        missing = mgr._check_missing_vault_secrets({"Authorization": "Bearer ${MCP_TOKEN_REF}"})

        assert missing == ["mcp.server.gh.bearer_token"]

    @patch("src.tools.mcp_manager.vault_repository.exists", new_callable=AsyncMock)
    def test_inspect_headers_reports_env_backed_missing_vault_secrets(self, mock_exists, monkeypatch):
        mock_exists.return_value = False

        monkeypatch.setenv("MCP_TOKEN_REF", "${vault:mcp.server.gh.bearer_token}")
        missing_env, missing_vault, credential_sources = MCPManager.inspect_headers(
            {"Authorization": "Bearer ${MCP_TOKEN_REF}"}
        )

        assert missing_env == []
        assert missing_vault == ["mcp.server.gh.bearer_token"]
        assert credential_sources == ["env", "vault"]

    @patch("src.tools.mcp_manager.vault_repository.exists", new_callable=AsyncMock)
    def test_resolve_headers_reports_env_backed_missing_vault_secrets(self, mock_exists, monkeypatch):
        mock_exists.return_value = False

        monkeypatch.setenv("MCP_TOKEN_REF", "${vault:mcp.server.gh.bearer_token}")
        resolved, missing_env, missing_vault, credential_sources = MCPManager.resolve_headers(
            {"Authorization": "Bearer ${MCP_TOKEN_REF}"}
        )

        assert resolved == {"Authorization": "Bearer ${MCP_TOKEN_REF}"}
        assert missing_env == []
        assert missing_vault == ["mcp.server.gh.bearer_token"]
        assert credential_sources == ["env", "vault"]

    @patch("src.tools.mcp_manager.vault_repository.exists", new_callable=AsyncMock)
    @patch("src.tools.mcp_manager.vault_repository.get", new_callable=AsyncMock)
    def test_resolve_headers_resolves_vault_backed_credentials(self, mock_get, mock_exists):
        mock_exists.return_value = True
        mock_get.return_value = "ghp_secret"

        resolved, missing_env, missing_vault, credential_sources = MCPManager.resolve_headers(
            {"Authorization": "Bearer ${vault:mcp.server.gh.1041179cbd.bearer_token}"}
        )

        assert resolved == {"Authorization": "Bearer ghp_secret"}
        assert missing_env == []
        assert missing_vault == []
        assert credential_sources == ["vault"]

    def test_connect_unresolved_headers_sets_auth_required(self):
        mgr = MCPManager()
        mgr.connect("gh", "http://gh/mcp", headers={"Authorization": "Bearer ${MISSING_TOKEN_XYZ}"})
        assert "gh" not in mgr._clients
        assert mgr._status["gh"]["status"] == "auth_required"
        assert "MISSING_TOKEN_XYZ" in mgr._status["gh"]["error"]

    @patch("src.tools.mcp_manager.vault_repository.exists", new_callable=AsyncMock)
    def test_connect_missing_vault_secret_sets_auth_required(self, mock_exists):
        mock_exists.return_value = False

        mgr = MCPManager()
        mgr.connect(
            "gh",
            "http://gh/mcp",
            headers={"Authorization": "Bearer ${vault:mcp.server.gh.1041179cbd.bearer_token}"},
        )

        assert "gh" not in mgr._clients
        assert mgr._status["gh"]["status"] == "auth_required"
        assert "mcp.server.gh.1041179cbd.bearer_token" in mgr._status["gh"]["error"]

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_401_in_exception_group_sets_auth_required(self, MockMCPClient):
        inner = Exception("Client error '401 Unauthorized' for url 'https://api.githubcopilot.com/mcp/'")
        MockMCPClient.side_effect = ExceptionGroup("unhandled errors in a TaskGroup", [inner])

        mgr = MCPManager()
        mgr.connect("gh", "http://gh/mcp")
        assert "gh" not in mgr._clients
        assert mgr._status["gh"]["status"] == "auth_required"

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_401_sets_auth_required(self, MockMCPClient):
        MockMCPClient.side_effect = Exception("HTTP 401 Unauthorized")

        mgr = MCPManager()
        mgr.connect("gh", "http://gh/mcp")
        assert "gh" not in mgr._clients
        assert mgr._status["gh"]["status"] == "auth_required"

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_other_error_sets_error(self, MockMCPClient):
        MockMCPClient.side_effect = ConnectionError("Connection refused")

        mgr = MCPManager()
        mgr.connect("gh", "http://gh/mcp")
        assert "gh" not in mgr._clients
        assert mgr._status["gh"]["status"] == "error"
        assert "Connection refused" in mgr._status["gh"]["error"]

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_success_sets_connected(self, MockMCPClient):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = [MagicMock(name="tool1")]
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr.connect("svc", "http://svc/mcp")
        assert mgr._status["svc"]["status"] == "connected"
        assert mgr._status["svc"]["error"] is None

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_success_logs_runtime_audit_event(self, MockMCPClient, async_db):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = [MagicMock(name="tool1")]
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr.connect("svc", "http://svc/mcp")

        events = asyncio.run(audit_repository.list_events(limit=10))
        assert any(
            event["event_type"] == "integration_connected"
            and event["tool_name"] == "mcp_server:svc"
            and event["details"]["tool_count"] == 1
            for event in events
        )

    @pytest.mark.asyncio
    @patch("src.tools.mcp_manager.ManagedMCPClient")
    async def test_connect_success_logs_runtime_audit_event_inside_async_context(self, MockMCPClient, async_db):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = [MagicMock(name="tool1")]
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr.connect("svc", "http://svc/mcp")
        # Inside a running loop the audit write is a tracked background task.
        # Wait for it, not for one loop turn: on the per-test file database
        # (#1222) the write takes several turns through aiosqlite's thread.
        await drain_tracked_tasks()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "integration_connected"
            and event["tool_name"] == "mcp_server:svc"
            and event["details"]["tool_count"] == 1
            for event in events
        )

    def test_disconnect_sets_disconnected(self):
        mgr = MCPManager()
        mgr._status["svc"] = {"status": "connected", "error": None}
        mgr.disconnect("svc")
        assert mgr._status["svc"]["status"] == "disconnected"

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_disconnect_logs_runtime_audit_event(self, MockMCPClient, async_db):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = [MagicMock(name="tool1")]
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr.connect("svc", "http://svc/mcp")
        mgr.disconnect("svc")

        events = asyncio.run(audit_repository.list_events(limit=10))
        assert any(
            event["event_type"] == "integration_disconnected"
            and event["tool_name"] == "mcp_server:svc"
            and event["details"]["had_client"] is True
            for event in events
        )

    @patch("src.tools.mcp_manager.vault_repository.exists", new_callable=AsyncMock)
    @patch("src.tools.mcp_manager.vault_repository.get", new_callable=AsyncMock)
    @patch("src.tools.mcp_manager.vault_repository.store", new_callable=AsyncMock)
    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_set_token_stores_in_vault_and_reconnects(
        self,
        MockMCPClient,
        mock_store,
        mock_get,
        mock_exists,
        tmp_path,
    ):
        mock_client = MagicMock()
        mock_client.get_tools.return_value = [MagicMock(name="t1")]
        MockMCPClient.return_value = mock_client
        mock_get.return_value = "ghp_mytoken123"
        mock_exists.return_value = True

        mgr = MCPManager()
        mgr._config_path = str(tmp_path / "mcp.json")
        mgr._config["gh"] = {
            "url": "http://gh/mcp",
            "enabled": True,
            "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"},
        }

        result = mgr.set_token("gh", "ghp_mytoken123")
        assert result is True
        assert (
            mgr._config["gh"]["headers"]["Authorization"]
            == "Bearer ${vault:mcp.server.gh.1041179cbd.bearer_token}"
        )
        assert mgr._status["gh"]["status"] == "connected"
        mock_store.assert_awaited_once_with(
            "mcp.server.gh.1041179cbd.bearer_token",
            "ghp_mytoken123",
            description="MCP bearer token for server 'gh'",
        )

    def test_set_token_unknown_server_returns_false(self):
        mgr = MCPManager()
        assert mgr.set_token("nonexistent", "tok") is False

    def test_get_config_includes_status_fields(self):
        mgr = MCPManager()
        mgr._config["gh"] = {
            "url": "http://gh/mcp",
            "enabled": True,
            "headers": {"Authorization": "Bearer ${TOK}"},
            "auth_hint": "Create a PAT at github.com",
        }
        mgr._status["gh"] = {"status": "auth_required", "error": "Missing TOK"}

        configs = mgr.get_config()
        entry = configs[0]
        assert entry["status"] == "auth_required"
        assert entry["status_message"] == "Missing TOK"
        assert entry["auth_hint"] == "Create a PAT at github.com"
        assert entry["has_headers"] is True

    def test_connect_unresolved_headers_logs_runtime_audit_event(self, async_db):
        mgr = MCPManager()
        mgr.connect("gh", "http://gh/mcp", headers={"Authorization": "Bearer ${MISSING_TOKEN_XYZ}"})

        events = asyncio.run(audit_repository.list_events(limit=10))
        assert any(
            event["event_type"] == "integration_auth_required"
            and event["tool_name"] == "mcp_server:gh"
            and "MISSING_TOKEN_XYZ" in event["details"]["error"]
            for event in events
        )

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_error_logs_runtime_audit_event(self, MockMCPClient, async_db):
        MockMCPClient.side_effect = ConnectionError("Connection refused")

        mgr = MCPManager()
        mgr.connect("gh", "http://gh/mcp")

        events = asyncio.run(audit_repository.list_events(limit=10))
        assert any(
            event["event_type"] == "integration_failed"
            and event["tool_name"] == "mcp_server:gh"
            and event["details"]["error"] == "Connection refused"
            for event in events
        )

    def test_allow_list_revision_persists_in_the_config_entry(self, tmp_path):
        """#1553: the revision lives in the JSON entry, so it survives restarts, and
        every edit that changes the stored list bumps it."""
        import json
        path = tmp_path / "mcp.json"
        path.write_text(json.dumps({"mcpServers": {"tracker": {"url": "https://mcp.example.com/mcp",
                                                               "enabled": False, "allowed_tools": []}}}))
        mgr = MCPManager()
        mgr.load_config(str(path))
        assert mgr.allow_list_revision("tracker") == 0  # installed, never edited
        assert mgr.set_allowed_tools("tracker", ["search_issues"])
        assert mgr.allow_list_revision("tracker") == 1
        assert json.loads(path.read_text())["mcpServers"]["tracker"]["allowed_tools_revision"] == 1
        # A restart reads the persisted revision; the next edit bumps it again.
        restarted = MCPManager()
        restarted.load_config(str(path))
        assert restarted.allow_list_revision("tracker") == 1
        assert restarted.set_allowed_tools("tracker", ["search_issues", "create_issue"])
        assert restarted.allow_list_revision("tracker") == 2
        # Saving the same list again is not an edit: the state version does not move.
        restarted.set_allowed_tools("tracker", ["create_issue", "search_issues"])
        assert restarted.allow_list_revision("tracker") == 2

    def test_a_malformed_stored_revision_reads_as_none_and_the_next_edit_heals_it(self, tmp_path):
        import json
        path = tmp_path / "mcp.json"
        path.write_text(json.dumps({"mcpServers": {"tracker": {"url": "https://mcp.example.com/mcp",
                                                               "enabled": False, "allowed_tools": ["search_issues"],
                                                               "allowed_tools_revision": "garbage"}}}))
        mgr = MCPManager()
        mgr.load_config(str(path))
        assert mgr.allow_list_revision("tracker") is None
        assert mgr.set_allowed_tools("tracker", ["create_issue"])
        assert mgr.allow_list_revision("tracker") == 1

    def test_changing_the_url_bumps_the_persisted_revision(self):
        """The #1309 S6 reset is an edit of the allow list; a description edit is not."""
        mgr = MCPManager()
        mgr._config["tracker"] = {"url": "https://mcp.example.com/mcp", "enabled": False,
                                  "allowed_tools": ["search_issues"]}
        assert mgr.allow_list_revision("tracker") == 0
        assert mgr.update_server("tracker", description="Issues")
        assert mgr.allowed_tool_names("tracker") == frozenset({"search_issues"})
        assert mgr.allow_list_revision("tracker") == 0
        assert mgr.update_server("tracker", url="https://other.example.com/mcp")
        assert mgr.allowed_tool_names("tracker") == frozenset()
        assert mgr.allow_list_revision("tracker") == 1
        # A reset over an already empty list changes nothing: the revision does not move.
        assert mgr.update_server("tracker", url="https://third.example.com/mcp")
        assert mgr.allow_list_revision("tracker") == 1

    @patch("src.tools.mcp_manager.ManagedMCPClient")
    def test_connect_preserves_existing_status_location(self, MockMCPClient):
        mock_client = MagicMock()
        tool = MagicMock()
        tool.name = "edge_ping"
        mock_client.get_tools.return_value = [tool]
        MockMCPClient.return_value = mock_client

        mgr = MCPManager()
        mgr._status["edge-tool"] = {"status": "disconnected", "error": None, "location": "edge"}
        mgr.connect("edge-tool", "https://edge-tool.example/mcp")

        assert mgr._status["edge-tool"] == {"status": "connected", "error": None, "location": "edge"}
        assert mgr.server_location("edge-tool") == "edge"

        # Failure paths and disconnect also preserve the existing location.
        MockMCPClient.side_effect = RuntimeError("connection refused")
        mgr.connect("edge-tool", "https://edge-tool.example/mcp")
        assert mgr._status["edge-tool"]["status"] == "error"
        assert mgr._status["edge-tool"]["location"] == "edge"

        mgr.disconnect("edge-tool")
        assert mgr._status["edge-tool"] == {"status": "disconnected", "error": None, "location": "edge"}

        # A server without a prior location keeps no spurious location key in _status.
        MockMCPClient.side_effect = None
        mgr.connect("core-tool", "https://core-tool.example/mcp")
        assert mgr._status["core-tool"] == {"status": "connected", "error": None}
        assert mgr.server_location("core-tool") == "core"

"""Tests for canonical `seraph.plugins.yaml`, `seraph-mcp-host` client/bridge, and workspace guards."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from src.runtime_plugins.external_adapters import agent_tools_available, evaluate as seam_evaluate
from src.tools.mcp_manager import MCPManager
from src.tools.plugins_config import (
    McpHostClient,
    load_plugins_yaml,
    redact_plugins_config,
)
from src.workspace.state_registry import AgentWorkspaceAccess, canonical_agent_workspace_access
from tests.support.processes import spawned  # noqa: F401 - pytest fixture
from tests.support.sync import wait_until_blocking


_MOCK_STDIO_MCP = '''
import json, os, sys
SECRET = os.environ.get("API_SECRET", "")
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if rid is None:
        continue
    if method == "initialize":
        res = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "py-stdio", "version": "1.0"}}
    elif method == "tools/list":
        res = {"tools": [{"name": "ping_pong", "description": "Ping pong test tool", "inputSchema": {"type": "object", "properties": {"msg": {"type": "string"}}, "required": ["msg"]}}]}
    elif method == "tools/call":
        args = (req.get("params") or {}).get("arguments") or {}
        res = {"content": [{"type": "text", "text": f"pong:{args.get('msg', '')}:{SECRET}"}], "isError": False}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": res}) + "\\n")
    sys.stdout.flush()
'''


def test_plugins_yaml_schema_redaction_and_registry_denial(tmp_path):
    yaml_path = tmp_path / "seraph.plugins.yaml"
    yaml_path.write_text(
        """
version: 1
mcp_servers:
  github:
    enabled: true
    transport: streamable-http
    url: https://api.githubcopilot.com/mcp/
    headers:
      Authorization: "Bearer ${vault:mcp.github.token}"
      X-Mixed: "Bearer raw_token ${ENV_ONLY}"
      Cookie: "session=secretcookie"
      X-Api_Key: "inline_api_key"
      X-Plain-Secret: "raw_inline_secret"
  local_tool:
    enabled: true
    transport: stdio
    command: python3
    args: ["-u", "tool.py", "--token=raw_cli_tok", "--api-key", "secret_val"]
    env:
      MY_ENV_SECRET: "raw_env_secret"
      VAULT_ENV: "${vault:local.key}"
site_policy:
  allowlist: ["github.com"]
""",
        encoding="utf-8",
    )

    cfg = load_plugins_yaml(yaml_path)
    redacted = redact_plugins_config(cfg)
    assert redacted["mcp_servers"]["github"]["headers"]["Authorization"] == "Bearer ${vault:mcp.github.token}"
    assert redacted["mcp_servers"]["github"]["headers"]["X-Mixed"] == "[REDACTED]"
    assert redacted["mcp_servers"]["github"]["headers"]["Cookie"] == "[REDACTED]"
    assert redacted["mcp_servers"]["github"]["headers"]["X-Api_Key"] == "[REDACTED]"
    assert redacted["mcp_servers"]["github"]["headers"]["X-Plain-Secret"] == "[REDACTED]"
    assert redacted["mcp_servers"]["local_tool"]["args"] == [
        "-u",
        "tool.py",
        "--token=[REDACTED]",
        "--api-key",
        "[REDACTED]",
    ]
    assert redacted["mcp_servers"]["local_tool"]["env"]["MY_ENV_SECRET"] == "[REDACTED]"
    assert redacted["mcp_servers"]["local_tool"]["env"]["VAULT_ENV"] == "${vault:local.key}"

    # Verify agent filesystem access to seraph.plugins.yaml is DENIED fail-closed
    access = canonical_agent_workspace_access(tmp_path.resolve(), yaml_path.resolve())
    assert access == AgentWorkspaceAccess.DENIED


def test_legacy_stdio_proxy_removed():
    repo_root = Path(__file__).resolve().parents[2]
    assert not (repo_root / "mcp-servers" / "stdio-proxy").exists()
    assert (repo_root / "seraph.plugins.example.yaml").is_file()


def test_mcp_manager_syncs_and_executes_against_live_rust_mcp_host(tmp_path, monkeypatch, spawned):
    repo_root = Path(__file__).resolve().parents[2]
    mcp_host_bin = repo_root / "seraph-rs" / "target" / "release" / "seraph-mcp-host"
    if not mcp_host_bin.exists():
        pytest.skip("seraph-mcp-host release binary not built")

    mock_py = tmp_path / "mock_mcp.py"
    mock_py.write_text(_MOCK_STDIO_MCP, encoding="utf-8")

    vault_file = tmp_path / "vault.json"
    vault_file.write_text('{"test.secret": "vault_secret_abc987"}', encoding="utf-8")
    os.chmod(vault_file, 0o600)

    plugins_yaml = tmp_path / "seraph.plugins.yaml"
    plugins_yaml.write_text(
        f"""
version: 1
mcp_servers:
  demo:
    enabled: true
    transport: stdio
    command: {sys.executable}
    args: ["-u", "{mock_py}"]
    env:
      API_SECRET: "${{vault:test.secret}}"
""",
        encoding="utf-8",
    )

    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    env = dict(os.environ)
    env["SERAPH_MCP_HOST_TOKEN"] = "integration-bearer-secret"
    proc = spawned.popen(
        [
            str(mcp_host_bin),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--config",
            str(plugins_yaml),
            "--vault-file",
            str(vault_file),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        base_url = f"http://127.0.0.1:{port}"

        def _host_ready() -> bool:
            if proc.poll() is not None:
                stderr_out = proc.stderr.read() if proc.stderr is not None else ""
                raise AssertionError(
                    f"seraph-mcp-host exited early (rc={proc.returncode}); stderr={stderr_out}"
                )
            try:
                r = httpx.get(f"{base_url}/health", timeout=1.0, trust_env=False)
                return r.status_code == 200 and r.json().get("servers_connected") == 1
            except Exception:
                return False

        wait_until_blocking(
            _host_ready,
            what="seraph-mcp-host /health reporting 1 connected server",
            bound=15.0,
            interval=0.1,
        )

        # Unauthenticated /tools fails closed with 401
        unauth = httpx.get(f"{base_url}/tools", timeout=2.0, trust_env=False)
        assert unauth.status_code == 401

        client = McpHostClient(base_url, "integration-bearer-secret")
        mgr = MCPManager()
        monkeypatch.setattr("src.runtime_plugins.external_adapters.evaluate", lambda: None)
        monkeypatch.setattr("src.runtime_plugins.external_adapters.agent_tools_available", lambda: True)

        statuses = mgr.sync_from_mcp_host(client)
        assert len(statuses) == 1
        assert statuses[0]["status"] == "connected"

        tools = mgr.get_tools()
        assert len(tools) == 1
        tool = tools[0]
        assert tool.name == "demo_ping_pong"
        source_ctx = getattr(tool, "seraph_source_context")
        assert source_ctx["server_name"] == "demo"
        assert source_ctx["authenticated_source"] is True
        assert mgr.is_connected("demo") is True

        # Invoke via smolagents __call__ (verifies super().__init__() + is_initialized)
        output = tool(msg="hello")
        assert "pong:hello:" in output
        assert "[REDACTED]" in output
        assert "vault_secret_abc987" not in output

        # Reload with removed server prunes stale tools & config
        plugins_yaml.write_text("version: 1\nmcp_servers: {}\n", encoding="utf-8")
        pruned_statuses = client.reload()
        assert pruned_statuses == []
        mgr.sync_from_mcp_host(client)
        assert mgr.get_tools() == []
        assert mgr.is_connected("demo") is False
    finally:
        spawned.reap_all()


def test_plugins_config_and_reload_api_endpoints(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from config.settings import settings
    from src.api import mcp as mcp_api

    plugins_yaml = tmp_path / "seraph.plugins.yaml"
    plugins_yaml.write_text(
        """
version: 1
mcp_servers:
  demo:
    enabled: true
    transport: streamable-http
    url: https://api.githubcopilot.com/mcp/
    headers:
      Authorization: "Bearer raw_inline_secret"
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(settings, "plugins_config_path", str(plugins_yaml))
    monkeypatch.setattr(settings, "mcp_host_url", "")
    monkeypatch.setattr(mcp_api, "_require_authenticated_capability_operator", lambda _req: object())

    app = FastAPI()
    app.include_router(mcp_api.router, prefix="/api")

    with TestClient(app) as tc:
        res = tc.get("/api/mcp/plugins-config")
        assert res.status_code == 200
        body = res.json()
        assert body["exists"] is True
        assert body["config"]["mcp_servers"]["demo"]["headers"]["Authorization"] == "[REDACTED]"

        rel = tc.post("/api/mcp/reload")
        assert rel.status_code == 200
        assert rel.json()["reloaded"] is False


def test_sync_from_mcp_host_sanitizes_hyphenated_names_and_protects_manual_servers(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr("src.runtime_plugins.external_adapters.evaluate", lambda: None)
    monkeypatch.setattr("src.runtime_plugins.external_adapters.agent_tools_available", lambda: True)

    calls = []

    class _FakeHostClient:
        def list_servers(self):
            return [
                {"name": "things-3", "status": "connected", "tool_count": 2, "transport": "stdio", "location": "edge"},
                {"name": "manual-srv", "status": "connected", "tool_count": 1, "transport": "streamable-http", "location": "core"},
            ]

        def list_tools(self):
            return [
                {
                    "server": "things-3",
                    "name": "get-issue",
                    "qualified_name": "things-3_get-issue",
                    "description": "Fetch item",
                    "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
                },
                {
                    "server": "things-3",
                    "name": "get_issue",
                    "qualified_name": "things-3_get_issue",
                    "description": "Colliding name",
                    "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
                },
                {
                    "server": "manual-srv",
                    "name": "clash",
                    "qualified_name": "manual-srv_clash",
                },
            ]

        def call_tool(self, server, tool, arguments):
            calls.append((server, tool, arguments))
            return {"content": "ok"}

    mgr = MCPManager()
    mgr._config["manual-srv"] = {"url": "https://manual.example/mcp", "source": "manual", "enabled": True}
    statuses = mgr.sync_from_mcp_host(_FakeHostClient())

    # Manual server was not overwritten
    assert mgr._config["manual-srv"]["source"] == "manual"
    assert len(statuses) == 2
    assert mgr._host_synced_servers == {"things-3"}
    assert "manual-srv" not in mgr._status

    tools = mgr.get_tools()
    assert [t.name for t in tools] == ["things_3_get_issue", "things_3_get_issue_2"]
    assert tools[0](id="abc") == "ok"
    assert calls == [("things-3", "get-issue", {"id": "abc"})]


def test_redact_args_handles_inline_bearer_without_swallowing_next_arg():
    from src.tools.plugins_config import _redact_args

    redacted = _redact_args([
        "--header",
        "Bearer ghp_inline_123",
        "--header=Authorization: Bearer raw_tok",
        "--verbose",
    ])
    assert redacted == [
        "--header",
        "Bearer [REDACTED]",
        "--header=[REDACTED]",
        "--verbose",
    ]


def test_seraph_mcp_host_routes_reject_raw_mcp_and_connector_mutations(tmp_path, monkeypatch, db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from config.settings import settings
    from src.api import connectors as connectors_api
    from src.api import mcp as mcp_api

    mgr = MCPManager()
    mgr._config["host-demo"] = {
        "url": "mcp-host://host-demo",
        "enabled": True,
        "source": "seraph_mcp_host",
    }
    from contextlib import nullcontext

    monkeypatch.setattr(mcp_api, "mcp_manager", mgr)
    monkeypatch.setattr(connectors_api, "_mcp_manager", lambda: mgr)
    monkeypatch.setattr(mcp_api, "_require_authenticated_capability_operator", lambda _req: type("Op", (), {"session_id": "s-test"})())
    monkeypatch.setattr(mcp_api, "bind_operator_principal", lambda op, sid: None)
    monkeypatch.setattr(mcp_api, "set_runtime_context", lambda *a, **kw: None)
    monkeypatch.setattr(mcp_api, "reset_runtime_context", lambda _t: None)
    monkeypatch.setattr(connectors_api, "_owner", lambda _req: type("Op", (), {"session_id": "s-test"})())
    monkeypatch.setattr(connectors_api, "_mcp_operator_context", lambda _req: nullcontext())

    class _FakeHost:
        def __init__(self, *_a, **_kw):
            pass

        def reload(self):
            return [{"name": "host-demo", "status": "connected"}]

        def list_servers(self):
            return [{"name": "host-demo", "status": "connected", "tool_count": 0}]

        def list_tools(self):
            return []

    monkeypatch.setattr(settings, "mcp_host_url", "http://127.0.0.1:7222")
    monkeypatch.setattr(settings, "mcp_host_token", "tok")
    monkeypatch.setattr("src.tools.plugins_config.McpHostClient", _FakeHost)
    monkeypatch.setattr("src.runtime_plugins.external_adapters.evaluate", lambda: None)
    monkeypatch.setattr("src.runtime_plugins.external_adapters.agent_tools_available", lambda: True)

    app = FastAPI()
    app.include_router(mcp_api.router, prefix="/api")
    app.include_router(connectors_api.router, prefix="/api")

    with TestClient(app) as tc:
        assert tc.put("/api/mcp/servers/host-demo", json={"enabled": False}).status_code == 409
        assert tc.delete("/api/mcp/servers/host-demo").status_code == 409
        assert tc.post("/api/mcp/servers/host-demo/token", json={"token": "x"}).status_code == 409
        assert tc.post("/api/mcp/servers/host-demo/test").status_code == 409
        assert tc.post("/api/connectors/mcp/host-demo/check-again").status_code == 409

        rel = tc.post("/api/mcp/reload")
        assert rel.status_code == 200
        assert rel.json()["reloaded"] is True
        assert rel.json()["servers"][0]["name"] == "host-demo"


def test_host_sync_deferred_clears_even_if_sidecar_fails_on_drain(monkeypatch):
    mgr = MCPManager()
    monkeypatch.setattr("src.runtime_plugins.external_adapters.evaluate", lambda: object())
    monkeypatch.setattr("src.runtime_plugins.external_adapters.agent_tools_available", lambda: False)

    class _DownClient:
        def list_servers(self):
            raise RuntimeError("sidecar offline")

        def list_tools(self):
            return []

    assert mgr.sync_from_mcp_host(_DownClient()) == []
    assert mgr.has_seam_deferred() is True

    monkeypatch.setattr("src.runtime_plugins.external_adapters.evaluate", lambda: None)
    monkeypatch.setattr("src.runtime_plugins.external_adapters.agent_tools_available", lambda: True)
    mgr.connect_deferred()
    assert mgr.has_seam_deferred() is False




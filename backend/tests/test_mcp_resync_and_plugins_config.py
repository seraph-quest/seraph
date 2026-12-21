"""Deterministic tests for Slice 7 (#1639): mcp-host auto-resync, SkillReadTool, and plugins-config API."""

from __future__ import annotations

import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from fastapi import HTTPException
from starlette.requests import Request

from config.settings import settings
from src.audit.repository import audit_repository
from src.auth.service import test_bypass_operator as _test_bypass_operator
from src.skills.loader import Skill
from src.tools.mcp_manager import MCPManager, McpHostSyncState
from src.tools.plugins_config import compute_plugins_config_revision, load_plugins_yaml
from src.tools.skill_read_tool import SkillReadTool
from tests.support.clock import fake_clock, timers_pending  # noqa: F401
from tests.support.network import deny_sockets, fixture_dns  # noqa: F401
from tests.support.sync import settle

pytestmark = pytest.mark.usefixtures("fixture_dns")


def _req(operator, path: str = "/api/mcp/plugins-config") -> Request:
    return Request(
        {
            "type": "http",
            "method": "PUT",
            "path": path,
            "headers": [],
            "query_string": b"",
            "state": {"operator": operator},
        }
    )


class _FakeMcpHostClient:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail_times: int = 0
        self.servers: list[dict] = []
        self.tools: list[dict] = []

    def reload(self) -> list[dict]:
        self.calls.append("reload")
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("sidecar down")
        return list(self.servers)

    def list_servers(self) -> list[dict]:
        self.calls.append("list_servers")
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("sidecar down")
        return list(self.servers)

    def list_tools(self) -> list[dict]:
        self.calls.append("list_tools")
        return list(self.tools)


def test_connect_deferred_syncs_mcp_memory_providers():
    mgr = MCPManager()
    client = _FakeMcpHostClient()
    client.servers = [
        {"name": "mem_srv", "status": "connected", "enabled": True, "transport": "stdio", "location": "core", "tool_count": 1}
    ]
    client.tools = [
        {"server": "mem_srv", "name": "recall", "description": "Recall", "input_schema": {"type": "object"}}
    ]
    mgr._mcp_host_client = client
    mgr._host_sync_deferred = True

    with (
        patch("src.runtime_plugins.external_adapters.evaluate", return_value=None),
        patch("src.runtime_plugins.external_adapters.agent_tools_available", return_value=True),
        patch("src.memory.mcp_provider.sync_mcp_memory_providers") as mock_sync_mem,
    ):
        mgr.connect_deferred()

    mock_sync_mem.assert_called_once_with(client)
    assert mgr.get_host_sync_status()["state"] == McpHostSyncState.CONNECTED.value


@pytest.mark.asyncio
async def test_mcp_host_watcher_late_start_seam_gate_pruning_and_clean_cancel(fake_clock):
    mgr = MCPManager()
    client = _FakeMcpHostClient()
    mgr._mcp_host_client = client
    seam_open = False

    def _eval_seam():
        return None if seam_open else SimpleNamespace(recovery="Seam closed")

    with (
        patch("src.runtime_plugins.external_adapters.evaluate", side_effect=_eval_seam),
        patch("src.runtime_plugins.external_adapters.agent_tools_available", side_effect=lambda: seam_open),
        patch("src.memory.mcp_provider.sync_mcp_memory_providers") as mock_sync_mem,
    ):
        task = mgr.start_mcp_host_watcher(base_backoff_secs=2.0, max_backoff_secs=8.0, healthy_interval_secs=30.0)
        assert task is not None

        # 1. Seam closed -> zero contact with sidecar.
        await timers_pending(fake_clock)
        assert mgr.get_host_sync_status()["state"] == McpHostSyncState.SEAM_CLOSED.value
        assert client.calls == []

        # 2. Seam opens, sidecar fails 3 times: reconnecting -> reconnecting -> degraded.
        seam_open = True
        client.fail_times = 3
        fake_clock.advance(2.0)
        await timers_pending(fake_clock)
        assert mgr.get_host_sync_status()["state"] == McpHostSyncState.RECONNECTING.value
        assert mgr.get_host_sync_status()["failures"] == 1

        fake_clock.advance(2.0)
        await timers_pending(fake_clock)
        assert mgr.get_host_sync_status()["state"] == McpHostSyncState.RECONNECTING.value
        assert mgr.get_host_sync_status()["failures"] == 2

        fake_clock.advance(4.0)
        await timers_pending(fake_clock)
        assert mgr.get_host_sync_status()["state"] == McpHostSyncState.DEGRADED.value
        assert mgr.get_host_sync_status()["failures"] == 3

        # 3. Sidecar recovers with two servers (one connected, one failed) -> degraded isolation.
        client.servers = [
            {"name": "alpha", "status": "connected", "enabled": True, "transport": "stdio", "location": "core", "tool_count": 1},
            {"name": "beta", "status": "error", "enabled": True, "transport": "stdio", "location": "core", "tool_count": 0, "error": "boom"},
        ]
        client.tools = [
            {"server": "alpha", "name": "ping", "description": "Ping", "input_schema": {"type": "object"}}
        ]
        fake_clock.advance(8.0)
        await timers_pending(fake_clock)
        assert mgr.get_host_sync_status()["state"] == McpHostSyncState.DEGRADED.value
        assert mgr.get_host_sync_status()["failures"] == 0
        assert "alpha" in mgr._tools and "beta" in mgr._status
        assert mock_sync_mem.call_count == 1

        # 4. Stale server removed & remaining server healthy -> connected + pruned.
        client.servers = [
            {"name": "alpha", "status": "connected", "enabled": True, "transport": "stdio", "location": "core", "tool_count": 1},
        ]
        fake_clock.advance(8.0)
        await timers_pending(fake_clock)
        assert mgr.get_host_sync_status()["state"] == McpHostSyncState.CONNECTED.value
        assert "beta" not in mgr._status
        assert "beta" not in mgr._tools
        assert "beta" not in mgr._config
        assert mock_sync_mem.call_count == 2

        # 5. Clean shutdown cancels watcher without leaving tasks pending.
        await mgr.stop_mcp_host_watcher()
        await settle()
        assert task.done()


def test_skill_read_tool_reports_disabled_vs_exact_missing_tools():
    disabled_skill = Skill(
        name="writer",
        description="Draft text",
        requires_tools=["read_file"],
        instructions="Write carefully.",
        file_path="/tmp/writer/SKILL.md",
        enabled=False,
    )
    missing_tool_skill = Skill(
        name="researcher",
        description="Research web",
        requires_tools=["web_search", "fetch_page", "read_file"],
        instructions="Search first.",
        file_path="/tmp/researcher/SKILL.md",
        enabled=True,
    )
    policy_skill = Skill(
        name="guarded",
        description="Blocked by extension policy",
        requires_tools=["read_file"],
        instructions="Guard.",
        file_path="/tmp/guarded/SKILL.md",
        enabled=True,
    )
    skills = {"writer": disabled_skill, "researcher": missing_tool_skill, "guarded": policy_skill}
    tool = SkillReadTool(active_tool_names=["read_file"])

    with (
        patch("src.tools.skill_read_tool.skill_manager.get_active_skills", return_value=[]),
        patch("src.tools.skill_read_tool.skill_manager.get_skill", side_effect=lambda name: skills.get(name)),
    ):
        assert tool.forward("writer") == "Skill 'writer' is currently disabled."
        assert tool.forward("researcher") == (
            "Skill 'researcher' is unavailable; missing required tools: fetch_page, web_search."
        )
        assert tool.forward("guarded") == "Skill 'guarded' is unavailable due to extension permission policy."
        assert tool.forward("missing") == "Unknown skill 'missing'. Active skills: none."


@pytest.mark.asyncio
async def test_validate_server_requires_capability_operator():
    from src.api.mcp import AddServerRequest, validate_server

    with pytest.raises(HTTPException) as exc:
        await validate_server(AddServerRequest(name="gh", url="https://example.com/mcp"), _req(None, "/api/mcp/servers/validate"))
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_plugins_config_validate_and_atomic_put(db, tmp_path, monkeypatch):
    from src.api.mcp import (
        PluginsConfigUpdateRequest,
        PluginsConfigValidateRequest,
        get_plugins_config,
        update_plugins_config,
        validate_plugins_config,
    )

    cfg_path = tmp_path / "seraph.plugins.yaml"
    initial_doc = {
        "version": 1,
        "mcp_servers": {
            "notes": {
                "enabled": True,
                "transport": "streamable-http",
                "location": "core",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer ${NOTES_TOKEN}", "X-Literal": "keep-me-raw"},
                "env": {"API_SECRET": "${vault:notes_secret}"},
                "args": [],
            }
        },
    }
    cfg_path.write_text(yaml.safe_dump(initial_doc), encoding="utf-8")
    monkeypatch.setattr(settings, "plugins_config_path", str(cfg_path))
    monkeypatch.setattr(settings, "mcp_host_url", "")
    operator = _test_bypass_operator()

    # 1. GET returns redacted config + SHA-256 revision + sync_status.
    fetched = await get_plugins_config(_req(operator))
    rev = fetched["revision"]
    assert fetched["exists"] is True
    assert rev == compute_plugins_config_revision(cfg_path)
    assert fetched["config"]["mcp_servers"]["notes"]["headers"]["Authorization"] == "Bearer ${NOTES_TOKEN}"
    assert fetched["config"]["mcp_servers"]["notes"]["headers"]["X-Literal"] == "[REDACTED]"
    assert "sync_status" in fetched

    # 2. Validate rejects raw secret literals.
    bad_val = await validate_plugins_config(
        PluginsConfigValidateRequest(
            config={
                "version": 1,
                "mcp_servers": {
                    "bad": {
                        "enabled": True,
                        "transport": "streamable-http",
                        "location": "core",
                        "url": "https://example.com/mcp",
                        "headers": {"Authorization": "Bearer sk-raw-secret-123"},
                    }
                },
            }
        ),
        _req(operator),
    )
    assert bad_val["valid"] is False
    assert any("Authorization" in issue for issue in bad_val["issues"])

    # 3. PUT rejects stale revision with 409.
    with pytest.raises(HTTPException) as conflict_exc:
        await update_plugins_config(
            PluginsConfigUpdateRequest(expected_revision="stale-rev", config=fetched["config"]),
            _req(operator),
        )
    assert conflict_exc.value.status_code == 409

    # 4. PUT rejects raw secret literals with 400.
    with pytest.raises(HTTPException) as secret_exc:
        await update_plugins_config(
            PluginsConfigUpdateRequest(
                expected_revision=rev,
                config={
                    "version": 1,
                    "mcp_servers": {
                        "notes": {
                            "enabled": True,
                            "transport": "streamable-http",
                            "location": "core",
                            "url": "https://example.com/mcp",
                            "env": {"SERVICE_TOKEN": "raw-token-value"},
                        }
                    },
                },
            ),
            _req(operator),
        )
    assert secret_exc.value.status_code == 400

    # 5. PUT preserves untouched [REDACTED] ref, writes atomically with 0600, and audits.
    updated_payload = fetched["config"]
    updated_payload["mcp_servers"]["notes"]["description"] = "Updated notes server"
    saved = await update_plugins_config(
        PluginsConfigUpdateRequest(expected_revision=rev, config=updated_payload),
        _req(operator),
    )
    assert saved["saved"] is True
    assert saved["revision"] != rev
    file_mode = stat.S_IMODE(Path(cfg_path).stat().st_mode)
    assert file_mode == 0o600
    reloaded = load_plugins_yaml(cfg_path)
    assert reloaded.mcp_servers["notes"].headers["X-Literal"] == "keep-me-raw"
    assert reloaded.mcp_servers["notes"].description == "Updated notes server"

    events = await audit_repository.list_events(limit=10)
    assert any(
        ev["event_type"] == "integration_updated" and ev["tool_name"] == "plugins_config:seraph.plugins.yaml"
        for ev in events
    )


@pytest.mark.asyncio
async def test_plugins_config_blocks_redacted_arg_smuggling_secret_prefixes_and_url_creds(db, tmp_path, monkeypatch):
    from src.api.mcp import (
        PluginsConfigUpdateRequest,
        PluginsConfigValidateRequest,
        get_mcp_host_status,
        get_plugins_config,
        update_plugins_config,
        validate_plugins_config,
    )

    cfg_path = tmp_path / "seraph.plugins.yaml"
    initial_doc = {
        "version": 1,
        "mcp_servers": {
            "cli": {
                "enabled": True,
                "transport": "stdio",
                "location": "core",
                "command": "node",
                "cwd": "/srv/cli",
                "allow_loopback_edge": True,
                "args": ["--token", "super-secret-value", "--mode=fast", "--api-key=raw-inline-key"],
                "env": {"NODE_ENV": "production"},
            }
        },
    }
    cfg_path.write_text(yaml.safe_dump(initial_doc), encoding="utf-8")
    monkeypatch.setattr(settings, "plugins_config_path", str(cfg_path))
    monkeypatch.setattr(settings, "mcp_host_url", "")
    operator = _test_bypass_operator()

    # 1. GET /api/mcp/host-status requires capability operator.
    with pytest.raises(HTTPException) as status_exc:
        await get_mcp_host_status(_req(None, "/api/mcp/host-status"))
    assert status_exc.value.status_code == 401

    fetched = await get_plugins_config(_req(operator))
    cfg = fetched["config"]
    assert cfg["mcp_servers"]["cli"]["cwd"] == "/srv/cli"
    assert cfg["mcp_servers"]["cli"]["allow_loopback_edge"] is True
    assert cfg["mcp_servers"]["cli"]["args"] == ["--token", "[REDACTED]", "--mode=fast", "--api-key=[REDACTED]"]

    # 2. Smuggling --token's [REDACTED] under --echo is rejected.
    smuggle = await validate_plugins_config(
        PluginsConfigValidateRequest(
            config={
                "version": 1,
                "mcp_servers": {
                    "cli": {
                        **cfg["mcp_servers"]["cli"],
                        "args": ["--echo", "[REDACTED]", "--mode=fast", "--api-key=[REDACTED]"],
                    }
                },
            }
        ),
        _req(operator),
    )
    assert smuggle["valid"] is False
    assert any("args[1]" in issue for issue in smuggle["issues"])

    # 3. Smuggling --api-key=[REDACTED] under --echo=[REDACTED] is rejected.
    smuggle_eq = await validate_plugins_config(
        PluginsConfigValidateRequest(
            config={
                "version": 1,
                "mcp_servers": {
                    "cli": {
                        **cfg["mcp_servers"]["cli"],
                        "args": ["--token", "[REDACTED]", "--mode=fast", "--echo=[REDACTED]"],
                    }
                },
            }
        ),
        _req(operator),
    )
    assert smuggle_eq["valid"] is False
    assert any("args[3]" in issue for issue in smuggle_eq["issues"])

    # 4. Underscore env secret (OPENAI_API_KEY) and raw secret prefix (sk-...) rejected.
    bad_env = await validate_plugins_config(
        PluginsConfigValidateRequest(
            config={
                "version": 1,
                "mcp_servers": {
                    "svc": {
                        "enabled": True,
                        "transport": "streamable-http",
                        "location": "core",
                        "url": "https://example.com/mcp",
                        "env": {"OPENAI_API_KEY": "raw-val"},
                        "headers": {"X-Custom": "sk-raw-123"},
                    }
                },
            }
        ),
        _req(operator),
    )
    assert bad_env["valid"] is False
    assert any("OPENAI_API_KEY" in issue for issue in bad_env["issues"])
    assert any("X-Custom" in issue for issue in bad_env["issues"])

    # 5. Embedded URL credentials and dual raw_yaml+config rejected.
    bad_url = await validate_plugins_config(
        PluginsConfigValidateRequest(
            config={
                "version": 1,
                "mcp_servers": {
                    "svc": {
                        "enabled": True,
                        "transport": "streamable-http",
                        "location": "core",
                        "url": "https://user:pass@example.com/mcp",
                    }
                },
            }
        ),
        _req(operator),
    )
    assert bad_url["valid"] is False
    assert any("embedded credentials" in issue for issue in bad_url["issues"])

    both = await validate_plugins_config(
        PluginsConfigValidateRequest(raw_yaml="version: 1\n", config=cfg),
        _req(operator),
    )
    assert both["valid"] is False
    assert any("not both" in issue for issue in both["issues"])

    # 5b. New server with [REDACTED] at args[1] fails validation cleanly (no IndexError).
    new_redacted = await validate_plugins_config(
        PluginsConfigValidateRequest(
            config={
                "version": 1,
                "mcp_servers": {
                    "brand_new": {
                        "enabled": True,
                        "transport": "stdio",
                        "location": "core",
                        "command": "node",
                        "args": ["foo", "[REDACTED]"],
                    }
                },
            }
        ),
        _req(operator),
    )
    assert new_redacted["valid"] is False
    assert any("args[1]" in issue for issue in new_redacted["issues"])

    # 6. Round-tripping untouched [REDACTED] args preserves secrets, cwd, and allow_loopback_edge.
    saved = await update_plugins_config(
        PluginsConfigUpdateRequest(expected_revision=fetched["revision"], config=cfg),
        _req(operator),
    )
    assert saved["saved"] is True
    reloaded = load_plugins_yaml(cfg_path)
    assert reloaded.mcp_servers["cli"].args == ["--token", "super-secret-value", "--mode=fast", "--api-key=raw-inline-key"]
    assert reloaded.mcp_servers["cli"].cwd == "/srv/cli"
    assert reloaded.mcp_servers["cli"].allow_loopback_edge is True

    # 7. Corrupted YAML can be repaired via PUT (rejects [REDACTED], accepts clean config).
    cfg_path.write_text("version: [broken", encoding="utf-8")
    broken_rev = compute_plugins_config_revision(cfg_path)
    with pytest.raises(HTTPException) as bad_repair:
        await update_plugins_config(
            PluginsConfigUpdateRequest(expected_revision=broken_rev, config=cfg),
            _req(operator),
        )
    assert bad_repair.value.status_code == 400
    assert bad_repair.value.detail["warnings"]
    clean_cfg = {
        "version": 1,
        "mcp_servers": {
            "clean": {
                "enabled": True,
                "transport": "streamable-http",
                "location": "core",
                "url": "https://example.com/mcp",
            }
        },
    }
    repaired = await update_plugins_config(
        PluginsConfigUpdateRequest(expected_revision=broken_rev, config=clean_cfg),
        _req(operator),
    )
    assert repaired["saved"] is True
    assert repaired["warnings"]


@pytest.mark.asyncio
async def test_resync_discards_stale_concurrent_snapshot_and_isolates_bad_tool():
    import asyncio
    import threading

    mgr = MCPManager()
    entered_first = threading.Event()
    release_first = threading.Event()

    class _GatedClient:
        def __init__(self, label: str, *, gate: bool = False) -> None:
            self.label = label
            self.gate = gate

        def list_servers(self) -> list[dict]:
            if self.gate:
                entered_first.set()
                release_first.wait(timeout=5.0)
            return [
                {
                    "name": self.label,
                    "status": "connected",
                    "enabled": True,
                    "transport": "stdio",
                    "location": "core",
                    "tool_count": 1,
                }
            ]

        def list_tools(self) -> list[dict]:
            return [
                {"server": self.label, "name": "ping", "description": "Ping", "input_schema": {"type": "object"}}
            ]

    with (
        patch("src.runtime_plugins.external_adapters.evaluate", return_value=None),
        patch("src.runtime_plugins.external_adapters.agent_tools_available", return_value=True),
        patch("src.memory.mcp_provider.sync_mcp_memory_providers"),
    ):
        slow = _GatedClient("stale_srv", gate=True)
        fast = _GatedClient("fresh_srv")
        task_slow = asyncio.create_task(mgr.resync_mcp_host(slow))
        await asyncio.to_thread(entered_first.wait, 5.0)

        res_fresh = await mgr.resync_mcp_host(fast)
        assert res_fresh["synced"] is True
        assert "fresh_srv" in mgr._status

        release_first.set()
        res_slow = await task_slow
        assert res_slow.get("stale") is True
        assert "fresh_srv" in mgr._status
        assert "stale_srv" not in mgr._status

        # Malformed tool spec on server B does not abort server A and marks host degraded.
        bad_client = _FakeMcpHostClient()
        bad_client.servers = [
            {"name": "good_a", "status": "connected", "enabled": True, "transport": "stdio", "location": "core", "tool_count": 1},
            {"name": "bad_b", "status": "connected", "enabled": True, "transport": "stdio", "location": "core", "tool_count": 1},
        ]
        bad_client.tools = [
            {"server": "good_a", "name": "ok_tool", "description": "OK", "input_schema": {"type": "object"}},
            {"server": "bad_b", "name": "bad_tool", "description": "Bad", "input_schema": {"type": "object"}},
        ]
        orig_build = __import__("src.tools.mcp_manager", fromlist=["_build_remote_mcp_tool"])._build_remote_mcp_tool

        def _flaky_build(client, spec, *, safe_name):
            if spec.get("server") == "bad_b":
                raise ValueError("malformed tool schema")
            return orig_build(client, spec, safe_name=safe_name)

        with patch("src.tools.mcp_manager._build_remote_mcp_tool", side_effect=_flaky_build):
            mgr.apply_mcp_host_snapshot(bad_client, bad_client.servers, bad_client.tools)

        assert len(mgr._tools["good_a"]) == 1
        assert mgr._tools["bad_b"] == []
        assert mgr._status["bad_b"]["status"] == "error"
        assert "malformed tool schema" in mgr._status["bad_b"]["error"]
        assert mgr.get_host_sync_status()["state"] == McpHostSyncState.DEGRADED.value


@pytest.mark.asyncio
async def test_review_fixes_secret_scrub_args_yaml_alias_extra_keys_seam_close_and_reload_audit(
    db, tmp_path, monkeypatch
):
    from src.api.mcp import PluginsConfigValidateRequest, reload_mcp_host, validate_plugins_config
    from src.tools.plugins_config import scrub_secret_text

    # 1. Content-level exception scrubbing strips bearer tokens, URL creds (incl. username-only), query secrets, and sk- keys.
    scrubbed = scrub_secret_text(
        "Failed https://alice:hunter2@example.com/mcp?api_key=sk-proj-99999 Authorization: Bearer tok12345 https://rawtok@host.test/"
    )
    assert "hunter2" not in scrubbed
    assert "sk-proj-99999" not in scrubbed
    assert "tok12345" not in scrubbed
    assert "rawtok@" not in scrubbed

    mgr = MCPManager()
    mgr._record_host_sync_failure(RuntimeError("GET https://u:p@x.test?token=abc Bearer secret123"))
    assert "secret123" not in str(mgr.get_host_sync_status()["error"])
    assert "u:p@" not in str(mgr.get_host_sync_status()["error"])

    # 2. Args/URL secret vectors, YAML aliases, extra keys, and whitespace names rejected.
    cfg_path = tmp_path / "seraph.plugins.yaml"
    monkeypatch.setattr(settings, "plugins_config_path", str(cfg_path))
    operator = _test_bypass_operator()

    # Legitimate -h / --ssh-host / --api-host / -host flags must NOT be blocked or redacted.
    legit_args = ["--ssh-host=jupyter", "--api-host=api.example.com", "-host", "example.com", "-h", "topic"]
    legit = await validate_plugins_config(
        PluginsConfigValidateRequest(
            config={
                "version": 1,
                "mcp_servers": {
                    "ok_cli": {
                        "transport": "stdio",
                        "command": "ssh",
                        "args": legit_args,
                    }
                },
            }
        ),
        _req(operator),
    )
    assert legit["valid"] is True
    assert legit["config"]["mcp_servers"]["ok_cli"]["args"] == legit_args

    for label, payload in (
        ("header-arg", {"raw_yaml": None, "config": {"version": 1, "mcp_servers": {"s": {"transport": "stdio", "command": "x", "args": ["-H", "Authorization: Bearer sk-raw-123"]}}}}),
        ("endpoint-key-arg", {"raw_yaml": None, "config": {"version": 1, "mcp_servers": {"s": {"transport": "stdio", "command": "x", "args": ["--endpoint-key=sk-raw-123"]}}}}),
        ("url-arg", {"raw_yaml": None, "config": {"version": 1, "mcp_servers": {"s": {"transport": "stdio", "command": "x", "args": ["--url=https://user:pass@example.com/mcp"]}}}}),
        ("query-secret", {"raw_yaml": None, "config": {"version": 1, "mcp_servers": {"s": {"transport": "streamable-http", "url": "https://example.com/mcp?api_key=sk-raw-123"}}}}),
        ("yaml-alias", {"raw_yaml": "version: 1\nbase: &b\n  url: https://example.com/mcp\nmcp_servers:\n  s: *b\n", "config": None}),
        ("extra-key", {"raw_yaml": None, "config": {"version": 1, "mcp_servers": {"s": {"transport": "stdio", "command": "x", "api_key": "sk-oops"}}}}),
        ("ws-name", {"raw_yaml": None, "config": {"version": 1, "mcp_servers": {" s ": {"transport": "stdio", "command": "x"}}}}),
    ):
        res = await validate_plugins_config(PluginsConfigValidateRequest(**payload), _req(operator))
        assert res["valid"] is False, f"expected {label} to fail validation"

    # 3. Symlink path rejected on validate.
    target = tmp_path / "real.yaml"
    target.write_text("version: 1\n", encoding="utf-8")
    link = tmp_path / "link.yaml"
    link.symlink_to(target)
    monkeypatch.setattr(settings, "plugins_config_path", str(link))
    with pytest.raises(HTTPException) as sym_exc:
        await validate_plugins_config(PluginsConfigValidateRequest(raw_yaml="version: 1\n"), _req(operator))
    assert sym_exc.value.status_code == 400
    monkeypatch.setattr(settings, "plugins_config_path", str(cfg_path))

    # 4. Seam closing mid-resync returns synced=False and skips memory provider sync.
    seam_open = True

    class _ClosingClient(_FakeMcpHostClient):
        def list_servers(self) -> list[dict]:
            nonlocal seam_open
            seam_open = False
            return [{"name": "a", "status": "connected", "enabled": True}]

    closing_client = _ClosingClient()
    with (
        patch("src.runtime_plugins.external_adapters.evaluate", side_effect=lambda: None if seam_open else SimpleNamespace(recovery="closed")),
        patch("src.runtime_plugins.external_adapters.agent_tools_available", side_effect=lambda: seam_open),
        patch("src.memory.mcp_provider.sync_mcp_memory_providers") as mock_mem,
    ):
        res = await mgr.resync_mcp_host(closing_client)
    assert res["synced"] is False
    assert res["state"] == McpHostSyncState.SEAM_CLOSED.value
    mock_mem.assert_not_called()

    # 5. POST /api/mcp/reload emits an audit event on success.
    monkeypatch.setattr(settings, "mcp_host_url", "http://127.0.0.1:7222")
    monkeypatch.setattr(settings, "mcp_host_token", "tok")
    fake_reload_client = _FakeMcpHostClient()
    fake_reload_client.servers = [{"name": "a", "status": "connected", "enabled": True}]
    with (
        patch("src.tools.plugins_config.McpHostClient", return_value=fake_reload_client),
        patch("src.runtime_plugins.external_adapters.evaluate", return_value=None),
        patch("src.runtime_plugins.external_adapters.agent_tools_available", return_value=True),
        patch("src.memory.mcp_provider.sync_mcp_memory_providers"),
    ):
        reloaded = await reload_mcp_host(_req(operator, "/api/mcp/reload"))
    assert reloaded["reloaded"] is True
    events = await audit_repository.list_events(limit=10)
    assert any(ev["event_type"] == "integration_succeeded" and ev["tool_name"] == "mcp_host:reload" for ev in events)


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://127.0.0.1:7222",
        "http://example.com:7222",
        "http://169.254.169.254:7222",
        "http://user:pass@127.0.0.1:7222",
        "http://@127.0.0.1:7222",
        "http://127.0.0.1:7222?foo=bar",
        "http://127.0.0.1:7222?",
        "http://127.0.0.1:7222#frag",
        "http://127.0.0.1:7222#",
        "http://127.0.0.1:notaport",
        "http://127.0.0.1:0",
        "http://127.0.0.1:7222\\@evil.example",
        "http://127.0.0.1:7222/\nX-Evil: 1",
        "http://127.0.0.1:7222/ bad",
        "ftp://127.0.0.1:7222",
        "",
    ],
)
def test_mcp_host_client_rejects_non_loopback_and_malformed_urls(bad_url: str):
    from src.tools.plugins_config import McpHostClient

    with pytest.raises(ValueError):
        McpHostClient(bad_url, "tok")


def test_mcp_host_client_accepts_loopback_and_disables_redirects():
    import httpx
    from src.tools.plugins_config import McpHostClient

    for good_url in (
        "http://127.0.0.1:7222",
        "http://localhost:7222/",
        "http://[::1]:7222",
    ):
        client = McpHostClient(good_url, "tok")
        with client._client() as http_client:
            assert isinstance(http_client, httpx.Client)
            assert http_client.follow_redirects is False
            assert http_client.trust_env is False

    # Spy on httpx.Client directly to verify kwargs passed by _client() across all 5 methods.
    observed_kwargs: list[dict] = []
    real_client = httpx.Client

    def _spy_httpx_client(*args, **kwargs):
        observed_kwargs.append(dict(kwargs))
        return real_client(
            *args,
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})
            ),
            **kwargs,
        )

    client = McpHostClient("http://127.0.0.1:7222", "tok")
    with patch("src.tools.plugins_config.httpx.Client", side_effect=_spy_httpx_client):
        for fn in (
            client.health,
            client.list_servers,
            client.list_tools,
            lambda: client.call_tool("srv", "tool"),
            client.reload,
        ):
            with pytest.raises(httpx.HTTPStatusError) as exc_info:
                fn()
            assert exc_info.value.response.status_code == 302
    assert len(observed_kwargs) == 5
    for kw in observed_kwargs:
        assert kw.get("follow_redirects") is False
        assert kw.get("trust_env") is False

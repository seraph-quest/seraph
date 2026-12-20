"""Deterministic tests for Hermes-style MCP memory providers (#1633)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from config.settings import settings
from src.db.models import MemoryCategory, MemoryKind
from src.memory.mcp_provider import (
    MCP_MEMORY_PROVIDER_KIND,
    McpMemoryProviderAdapter,
    sync_mcp_memory_providers,
)
from src.memory.providers import (
    MemoryProviderRetrievalResult,
    MemoryProviderWritebackResult,
    get_memory_provider_adapter,
    list_memory_provider_inventory,
    register_memory_provider_adapter,
    retrieve_additive_memory_provider_context,
)
from src.memory.types import ConsolidatedMemoryItem
from src.runtime_plugins import external_adapters
from src.runtime_plugins.capability_seams import SeamBlock
from src.tools.plugins_config import (
    MemoryProviderCapability,
    MemoryProviderYamlConfig,
    load_plugins_yaml,
    redact_plugins_config,
)


class _FakeMcpClient:
    def __init__(
        self,
        responses: dict[tuple[str, str], Any] | None = None,
        *,
        raise_exc: Exception | None = None,
    ) -> None:
        self.responses = responses or {}
        self.raise_exc = raise_exc
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def call_tool(self, server: str, tool: str, arguments: dict[str, Any] | None = None) -> Any:
        args = dict(arguments or {})
        self.calls.append((server, tool, args))
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.responses.get((server, tool), {"ok": True, "is_error": False, "hits": []})


class _DummyExtensionAdapter:
    name = "ext_native"
    provider_kind = "extension_custom"
    capabilities = ("retrieval",)

    def health(self) -> dict[str, Any]:
        return {"status": "ready", "summary": "extension ok"}

    async def retrieve(self, **kwargs: Any) -> MemoryProviderRetrievalResult:
        _ = kwargs
        return MemoryProviderRetrievalResult()

    async def writeback(self, **kwargs: Any) -> MemoryProviderWritebackResult:
        _ = kwargs
        return MemoryProviderWritebackResult()


def _write_plugins_yaml(path: Path, body: str) -> Path:
    path.write_text(body.strip() + "\n", encoding="utf-8")
    return path


def test_plugins_yaml_memory_provider_schema_and_redaction(tmp_path: Path) -> None:
    cfg_path = _write_plugins_yaml(
        tmp_path / "seraph.plugins.yaml",
        """
version: 1
mcp_servers:
  hermes_mem:
    enabled: true
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    headers:
      Authorization: "Bearer super-secret-token"
    memory_provider:
      enabled: true
      retrieve_tool: " search_memories "
      writeback_tool: " add_memory "
      capabilities: [retrieval, consolidation]
""",
    )
    cfg = load_plugins_yaml(cfg_path)
    mp = cfg.mcp_servers["hermes_mem"].memory_provider
    assert mp is not None
    assert mp.enabled is True
    assert mp.retrieve_tool == "search_memories"
    assert mp.writeback_tool == "add_memory"
    assert mp.capabilities == [
        MemoryProviderCapability.RETRIEVAL,
        MemoryProviderCapability.CONSOLIDATION,
    ]
    redacted = redact_plugins_config(cfg)
    assert redacted["mcp_servers"]["hermes_mem"]["headers"]["Authorization"] == "[REDACTED]"
    assert redacted["mcp_servers"]["hermes_mem"]["memory_provider"]["retrieve_tool"] == "search_memories"

    bad_cap_path = _write_plugins_yaml(
        tmp_path / "bad_cap.yaml",
        """
version: 1
mcp_servers:
  bad:
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      retrieve_tool: search_memories
      capabilities: [nonexistent_cap]
""",
    )
    with pytest.raises((ValidationError, ValueError)):
        load_plugins_yaml(bad_cap_path)

    unknown_field_path = _write_plugins_yaml(
        tmp_path / "unknown_field.yaml",
        """
version: 1
mcp_servers:
  bad:
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      retrieve_tool: search_memories
      write_back_tool: add_memory
""",
    )
    with pytest.raises((ValidationError, ValueError)):
        load_plugins_yaml(unknown_field_path)

    collision_path = _write_plugins_yaml(
        tmp_path / "collision.yaml",
        """
version: 1
mcp_servers:
  bad:
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      retrieve_tool: search_memories
      query_arg: q
      limit_arg: q
""",
    )
    with pytest.raises((ValidationError, ValueError)):
        load_plugins_yaml(collision_path)

    reserved_path = _write_plugins_yaml(
        tmp_path / "reserved.yaml",
        """
version: 1
mcp_servers:
  bad:
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      retrieve_tool: search_memories
      content_arg: session_id
""",
    )
    with pytest.raises((ValidationError, ValueError)):
        load_plugins_yaml(reserved_path)


def test_sync_registers_and_prunes_only_mcp_memory_adapters(tmp_path: Path) -> None:
    register_memory_provider_adapter(_DummyExtensionAdapter())
    yaml_path = _write_plugins_yaml(
        tmp_path / "seraph.plugins.yaml",
        """
version: 1
mcp_servers:
  ext_native:
    enabled: true
    transport: streamable-http
    url: http://127.0.0.1:8080/mcp
    memory_provider:
      enabled: true
      retrieve_tool: search
  alpha_mem:
    enabled: true
    transport: streamable-http
    url: http://127.0.0.1:8081/mcp
    memory_provider:
      enabled: true
      retrieve_tool: search
  beta_mem:
    enabled: true
    transport: streamable-http
    url: http://127.0.0.1:8082/mcp
    memory_provider:
      enabled: false
      retrieve_tool: search
""",
    )
    client = _FakeMcpClient()
    names = sync_mcp_memory_providers(client, path=yaml_path)  # type: ignore[arg-type]
    assert names == ["alpha_mem"]
    assert get_memory_provider_adapter("alpha_mem") is not None
    assert get_memory_provider_adapter("alpha_mem").provider_kind == MCP_MEMORY_PROVIDER_KIND  # type: ignore[union-attr]
    assert get_memory_provider_adapter("beta_mem") is None
    # Non-MCP extension adapter must NOT be overwritten by a colliding YAML server name.
    assert get_memory_provider_adapter("ext_native").provider_kind == "extension_custom"  # type: ignore[union-attr]

    # Removing alpha_mem from YAML prunes only alpha_mem, leaving ext_native untouched.
    _write_plugins_yaml(
        yaml_path,
        """
version: 1
mcp_servers: {}
""",
    )
    assert sync_mcp_memory_providers(client, path=yaml_path) == []  # type: ignore[arg-type]
    assert get_memory_provider_adapter("alpha_mem") is None
    assert get_memory_provider_adapter("ext_native") is not None


async def test_inventory_and_quality_gated_retrieval(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    yaml_path = _write_plugins_yaml(
        tmp_path / "seraph.plugins.yaml",
        """
version: 1
mcp_servers:
  hermes_mem:
    enabled: true
    description: External Hermes memory mirror
    transport: streamable-http
    url: http://127.0.0.1:8083/mcp
    memory_provider:
      enabled: true
      retrieve_tool: search_memories
      capabilities: [retrieval]
""",
    )
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "plugins_config_path", str(yaml_path))

    now_iso = datetime.now(timezone.utc).isoformat()
    client = _FakeMcpClient(
        responses={
            ("hermes_mem", "search_memories"): {
                "ok": True,
                "is_error": False,
                "content": [],
                "structured_content": {
                    "hits": [
                        {
                            "id": "mem-1",
                            "text": "User prefers concise\n\nengineering plans for seraph",
                            "score": 0.92,
                            "confidence": 0.88,
                            "bucket": "preference",
                            "privacy_boundary": "standard",
                            "created_at": now_iso,
                        },
                        {
                            "id": "mem-secret",
                            "text": "API token secret for seraph engineering",
                            "score": 0.99,
                            "confidence": 0.99,
                            "bucket": "preference",
                            "privacy_boundary": "secret",
                            "created_at": now_iso,
                        },
                        {
                            "text": "Incomplete hit without id or created_at",
                            "score": True,
                            "confidence": float("inf"),
                            "bucket": "preference",
                            "privacy_boundary": "standard",
                        },
                    ]
                },
            }
        }
    )
    sync_mcp_memory_providers(client, path=yaml_path)  # type: ignore[arg-type]

    inventory = list_memory_provider_inventory()
    entries = [p for p in inventory["providers"] if p["name"] == "hermes_mem"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry["provider_kind"] == MCP_MEMORY_PROVIDER_KIND
    assert entry["runtime_state"] == "ready"
    assert entry["configured"] is True
    assert entry["quality_declaration"]["conflict_behavior"] == "guardian_wins"
    assert entry["quality_declaration"]["provenance"] == "external_advisory"

    agg = await retrieve_additive_memory_provider_context(query="seraph engineering plans", limit=25)
    assert client.calls == [("hermes_mem", "search_memories", {"query": "seraph engineering plans", "limit": 10})]
    assert agg.degraded is False
    assert "concise engineering plans" in agg.context
    assert "API token secret" not in agg.context
    assert "Incomplete hit" not in agg.context


async def test_retrieval_and_writeback_treat_mcp_tool_errors_as_failures() -> None:
    cfg = MemoryProviderYamlConfig(
        retrieve_tool="search_memories",
        writeback_tool="add_memory",
        capabilities=[MemoryProviderCapability.RETRIEVAL, MemoryProviderCapability.CONSOLIDATION],
    )
    error_client = _FakeMcpClient(
        responses={
            ("hermes_mem", "search_memories"): {
                "ok": False,
                "is_error": True,
                "content": [{"type": "text", "text": "Error: unauthorized"}],
            },
            ("hermes_mem", "add_memory"): {
                "ok": False,
                "is_error": True,
                "content": [{"type": "text", "text": "Error: read-only"}],
            },
        }
    )
    adapter = McpMemoryProviderAdapter(
        server_name="hermes_mem",
        config=cfg,
        client=error_client,  # type: ignore[arg-type]
    )
    ret = await adapter.retrieve(query="roadmap", limit=5)
    assert ret.degraded is True
    assert ret.hits == ()
    assert "unauthorized" not in ret.summary

    sample = (
        ConsolidatedMemoryItem(
            text="Prefer English responses.",
            kind=MemoryKind.preference,
            category=MemoryCategory.preference,
            confidence=0.9,
            importance=0.8,
        ),
    )
    wb = await adapter.writeback(memories=sample, session_id="s1", trigger="turn_end")
    assert wb.stored_count == 0
    assert wb.write_failure_count == 1
    assert wb.degraded is True


async def test_external_adapters_seam_closed_blocks_all_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    block = SeamBlock(
        domain="seraph.external-adapters.v1",
        capability="external_adapters",
        state="stopped",
        reason="paused_for_test",
    )
    monkeypatch.setattr(external_adapters, "evaluate", lambda: block)

    client = _FakeMcpClient()
    adapter = McpMemoryProviderAdapter(
        server_name="hermes_mem",
        config=MemoryProviderYamlConfig(
            retrieve_tool="search_memories",
            writeback_tool="add_memory",
            capabilities=[MemoryProviderCapability.RETRIEVAL, MemoryProviderCapability.CONSOLIDATION],
        ),
        client=client,  # type: ignore[arg-type]
    )
    assert adapter.health()["status"] == "unavailable"
    ret = await adapter.retrieve(query="roadmap", limit=5)
    assert ret.degraded is True
    assert ret.hits == ()
    wb = await adapter.writeback(
        memories=(
            ConsolidatedMemoryItem(
                text="Prefer English responses.",
                kind=MemoryKind.preference,
                category=MemoryCategory.preference,
                confidence=0.9,
                importance=0.8,
            ),
        ),
        session_id="s1",
        trigger="turn_end",
    )
    assert wb.stored_count == 0
    assert wb.write_failure_count == 1
    assert wb.degraded is True
    assert client.calls == []


async def test_retrieval_fails_closed_on_mcp_exception() -> None:
    cfg = MemoryProviderYamlConfig(
        retrieve_tool="search_memories",
        capabilities=[MemoryProviderCapability.RETRIEVAL],
    )
    adapter = McpMemoryProviderAdapter(
        server_name="hermes_mem",
        config=cfg,
        client=_FakeMcpClient(raise_exc=RuntimeError("boom")),  # type: ignore[arg-type]
    )
    result = await adapter.retrieve(query="roadmap", limit=5)
    assert result.degraded is True
    assert result.hits == ()
    assert "guardian memory remains authoritative" in result.summary


async def test_writeback_respects_consolidation_capability() -> None:
    sample = (
        ConsolidatedMemoryItem(
            text="Prefer English responses in voice mode.",
            kind=MemoryKind.preference,
            category=MemoryCategory.preference,
            confidence=0.9,
            importance=0.8,
        ),
    )
    client = _FakeMcpClient()

    read_only = McpMemoryProviderAdapter(
        server_name="hermes_ro",
        config=MemoryProviderYamlConfig(
            retrieve_tool="search_memories",
            writeback_tool="add_memory",
            capabilities=[MemoryProviderCapability.RETRIEVAL],
        ),
        client=client,  # type: ignore[arg-type]
    )
    ro_res = await read_only.writeback(memories=sample, session_id="s1", trigger="turn_end")
    assert ro_res.stored_count == 0
    assert client.calls == []

    rw = McpMemoryProviderAdapter(
        server_name="hermes_rw",
        config=MemoryProviderYamlConfig(
            retrieve_tool="search_memories",
            writeback_tool="add_memory",
            capabilities=[MemoryProviderCapability.RETRIEVAL, MemoryProviderCapability.CONSOLIDATION],
        ),
        client=client,  # type: ignore[arg-type]
    )
    rw_res = await rw.writeback(memories=sample, session_id="s1", trigger="turn_end")
    assert rw_res.stored_count == 1
    assert rw_res.write_failure_count == 0
    assert rw_res.degraded is False
    assert client.calls[0][0] == "hermes_rw"
    assert client.calls[0][1] == "add_memory"
    assert client.calls[0][2]["content"] == "Prefer English responses in voice mode."


async def test_retrieval_explicit_empty_structured_content_does_not_fall_through() -> None:
    cfg = MemoryProviderYamlConfig(
        retrieve_tool="search_memories",
        capabilities=[MemoryProviderCapability.RETRIEVAL],
    )
    for structured in ([], {"hits": []}):
        client = _FakeMcpClient(
            responses={
                ("hermes_mem", "search_memories"): {
                    "ok": True,
                    "is_error": False,
                    "structured_content": structured,
                    "content": [{"type": "text", "text": '[{"content":"stale fallback"}]'}],
                }
            }
        )
        adapter = McpMemoryProviderAdapter(
            server_name="hermes_mem",
            config=cfg,
            client=client,  # type: ignore[arg-type]
        )
        result = await adapter.retrieve(query="roadmap", limit=5)
        assert result.degraded is False
        assert result.hits == ()

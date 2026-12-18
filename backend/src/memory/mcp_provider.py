"""Hermes-style MCP memory provider adapter backed by `seraph.plugins.yaml`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config.settings import settings
from src.memory.providers import (
    MemoryProviderHit,
    MemoryProviderRetrievalResult,
    MemoryProviderWritebackResult,
    _REGISTERED_MEMORY_PROVIDER_ADAPTERS,
    register_memory_provider_adapter,
    unregister_memory_provider_adapter,
)
from src.memory.types import ConsolidatedMemoryItem
from src.tools.plugins_config import (
    McpHostClient,
    MemoryProviderCapability,
    MemoryProviderYamlConfig,
    load_plugins_yaml,
)

logger = logging.getLogger(__name__)

MCP_MEMORY_PROVIDER_KIND = "mcp_memory"
_SUPPRESSION_RULES = ("stale_provider_evidence", "irrelevant_provider_evidence")
_DEFAULT_SCORE = 0.7
_DEFAULT_CONFIDENCE = 0.7
_MAX_RETRIEVE_LIMIT = 10
_MIN_RETRIEVE_LIMIT = 1


@dataclass(frozen=True)
class McpMemoryProviderDescriptor:
    server_name: str
    description: str
    enabled: bool
    config: MemoryProviderYamlConfig

    @property
    def capabilities(self) -> tuple[str, ...]:
        return tuple(cap.value for cap in self.config.capabilities)


def default_plugins_yaml_path() -> Path:
    configured = settings.plugins_config_path.strip()
    if configured:
        return Path(configured)
    return Path(os.path.join(settings.workspace_dir, "seraph.plugins.yaml"))


def _single_line(raw: object) -> str:
    return " ".join(str(raw or "").split()).strip()


def _clamp_unit_float(raw: object, default: float) -> float:
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN check
        return default
    return max(0.0, min(1.0, value))


def _parse_created_at(raw: object) -> datetime:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        candidate = raw.strip()
        if candidate.endswith("Z"):
            candidate = f"{candidate[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(candidate)
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _extract_raw_entries(result: Any) -> list[Any]:
    if isinstance(result, list):
        return result
    if not isinstance(result, dict):
        return []
    for key in ("hits", "items", "memories"):
        val = result.get(key)
        if isinstance(val, list):
            return val
    content = result.get("content")
    if isinstance(content, list):
        extracted: list[Any] = []
        for block in content:
            if isinstance(block, dict):
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    stripped = text.strip()
                    if stripped.startswith(("{", "[")):
                        try:
                            parsed = json.loads(stripped)
                        except ValueError:
                            extracted.append({"text": stripped})
                            continue
                        if isinstance(parsed, list):
                            extracted.extend(parsed)
                        elif isinstance(parsed, dict):
                            nested = _extract_raw_entries(parsed)
                            extracted.extend(nested if nested else [parsed])
                        else:
                            extracted.append({"text": stripped})
                    else:
                        extracted.append({"text": stripped})
            elif isinstance(block, str) and block.strip():
                extracted.append({"text": block.strip()})
        return extracted
    if isinstance(result.get("text"), str) and result["text"].strip():
        return [result]
    return []


def _parse_hits_from_tool_result(
    result: Any,
    *,
    server_name: str,
    limit: int,
) -> tuple[MemoryProviderHit, ...]:
    raw_entries = _extract_raw_entries(result)
    hits: list[MemoryProviderHit] = []
    for idx, entry in enumerate(raw_entries):
        if len(hits) >= limit:
            break
        if isinstance(entry, str):
            text = _single_line(entry)
            if not text:
                continue
            hits.append(
                MemoryProviderHit(
                    text=text,
                    score=_DEFAULT_SCORE,
                    provider_name=server_name,
                    evidence_id=f"{server_name}:{idx}",
                    bucket="external_memory",
                    source=MCP_MEMORY_PROVIDER_KIND,
                    created_at=datetime.now(timezone.utc),
                    confidence=_DEFAULT_CONFIDENCE,
                    privacy_boundary="standard",
                    provenance="external_advisory",
                    conflict_behavior="guardian_wins",
                    suppression_rules=_SUPPRESSION_RULES,
                )
            )
            continue
        if not isinstance(entry, dict):
            continue
        raw_text = entry.get("text") or entry.get("content") or entry.get("memory") or entry.get("summary")
        text = _single_line(raw_text)
        if not text:
            continue
        evidence_id = _single_line(entry.get("evidence_id") or entry.get("id")) or f"{server_name}:{idx}"
        bucket = _single_line(entry.get("bucket") or entry.get("kind")) or "external_memory"
        score = _clamp_unit_float(entry.get("score"), _DEFAULT_SCORE)
        confidence = _clamp_unit_float(entry.get("confidence"), _DEFAULT_CONFIDENCE)
        raw_privacy = str(entry.get("privacy_boundary") or "").strip()
        privacy_boundary = "shared" if raw_privacy == "shared" else "standard"
        created_at = _parse_created_at(entry.get("created_at") or entry.get("updated_at") or entry.get("timestamp"))
        hits.append(
            MemoryProviderHit(
                text=text,
                score=score,
                provider_name=server_name,
                evidence_id=evidence_id,
                bucket=bucket,
                source=MCP_MEMORY_PROVIDER_KIND,
                created_at=created_at,
                confidence=confidence,
                privacy_boundary=privacy_boundary,
                provenance="external_advisory",
                conflict_behavior="guardian_wins",
                suppression_rules=_SUPPRESSION_RULES,
            )
        )
    return tuple(hits)


class McpMemoryProviderAdapter:
    """Adapter connecting a `seraph.plugins.yaml` MCP server to `MemoryProviderAdapter`."""

    provider_kind = MCP_MEMORY_PROVIDER_KIND

    def __init__(
        self,
        *,
        server_name: str,
        config: MemoryProviderYamlConfig,
        client: McpHostClient | None,
    ) -> None:
        self.name = server_name
        self._server_name = server_name
        self._config = config
        self._client = client
        self.capabilities = tuple(cap.value for cap in config.capabilities)

    def health(self) -> dict[str, Any]:
        if self._client is None:
            return {
                "status": "unavailable",
                "summary": f"MCP host client is not configured for memory server '{self._server_name}'.",
            }
        return {
            "status": "ready",
            "summary": f"MCP memory server '{self._server_name}' connected via seraph-mcp-host (guardian_wins).",
        }

    async def retrieve(
        self,
        *,
        query: str,
        active_projects: tuple[str, ...] = (),
        limit: int = 4,
        config: dict[str, Any] | None = None,
    ) -> MemoryProviderRetrievalResult:
        _ = (active_projects, config)
        if not query.strip():
            return MemoryProviderRetrievalResult(hits=(), degraded=False, summary="Empty query skipped.")
        if self._client is None:
            return MemoryProviderRetrievalResult(
                hits=(),
                degraded=True,
                summary=f"MCP memory server '{self._server_name}' unavailable: no MCP host client.",
                notes=("Canonical guardian memory remains authoritative.",),
            )
        bounded_limit = max(_MIN_RETRIEVE_LIMIT, min(_MAX_RETRIEVE_LIMIT, int(limit)))
        arguments: dict[str, Any] = {
            self._config.query_arg: query.strip(),
            self._config.limit_arg: bounded_limit,
        }
        try:
            raw_result = await asyncio.to_thread(
                self._client.call_tool,
                self._server_name,
                self._config.retrieve_tool,
                arguments,
            )
        except Exception as exc:
            logger.debug("MCP memory provider '%s' retrieval failed: %s", self._server_name, exc)
            return MemoryProviderRetrievalResult(
                hits=(),
                degraded=True,
                summary=f"MCP memory server '{self._server_name}' retrieval failed; guardian memory remains authoritative.",
                notes=(f"Retrieval error: {exc.__class__.__name__}",),
            )
        hits = _parse_hits_from_tool_result(
            raw_result,
            server_name=self._server_name,
            limit=bounded_limit,
        )
        return MemoryProviderRetrievalResult(
            hits=hits,
            degraded=False,
            summary=f"Retrieved {len(hits)} advisory hit(s) from MCP memory server '{self._server_name}'.",
        )

    async def writeback(
        self,
        *,
        memories: tuple[ConsolidatedMemoryItem, ...],
        session_id: str,
        trigger: str,
        workflow_name: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> MemoryProviderWritebackResult:
        _ = (workflow_name, config)
        if not memories:
            return MemoryProviderWritebackResult(stored_count=0, summary="No memories to write back.")
        if MemoryProviderCapability.CONSOLIDATION not in self._config.capabilities or not self._config.writeback_tool:
            return MemoryProviderWritebackResult(
                stored_count=0,
                summary="Writeback skipped because consolidation or writeback_tool is not declared.",
            )
        if self._client is None:
            return MemoryProviderWritebackResult(
                stored_count=0,
                write_failure_count=len(memories),
                degraded=True,
                summary=f"MCP memory server '{self._server_name}' unavailable for writeback.",
            )
        stored_count = 0
        write_failure_count = 0
        accepted_kinds: list[str] = []
        for item in memories:
            content = _single_line(getattr(item, "text", "") or getattr(item, "summary", ""))
            if not content:
                continue
            kind = getattr(item, "kind", None)
            kind_str = kind.value if hasattr(kind, "value") else str(kind or "fact")
            arguments = {
                self._config.content_arg: content,
                "kind": kind_str,
                "session_id": session_id,
                "trigger": trigger,
            }
            try:
                await asyncio.to_thread(
                    self._client.call_tool,
                    self._server_name,
                    self._config.writeback_tool,
                    arguments,
                )
            except Exception as exc:
                logger.debug("MCP memory provider '%s' writeback failed: %s", self._server_name, exc)
                write_failure_count += 1
            else:
                stored_count += 1
                if kind_str not in accepted_kinds:
                    accepted_kinds.append(kind_str)
        degraded = write_failure_count > 0
        return MemoryProviderWritebackResult(
            stored_count=stored_count,
            write_failure_count=write_failure_count,
            degraded=degraded,
            summary=f"Mirrored {stored_count} memory item(s) to '{self._server_name}' ({write_failure_count} failed).",
            accepted_kinds=tuple(accepted_kinds),
        )


def load_mcp_memory_provider_descriptors(path: Path | None = None) -> list[McpMemoryProviderDescriptor]:
    cfg_path = path if path is not None else default_plugins_yaml_path()
    if not cfg_path.is_file():
        return []
    try:
        cfg = load_plugins_yaml(cfg_path)
    except Exception as exc:
        logger.warning("Ignoring invalid seraph.plugins.yaml while loading MCP memory providers: %s", exc)
        return []
    descriptors: list[McpMemoryProviderDescriptor] = []
    for server_name, entry in cfg.mcp_servers.items():
        if entry.memory_provider is None:
            continue
        descriptors.append(
            McpMemoryProviderDescriptor(
                server_name=server_name,
                description=entry.description or f"MCP memory server '{server_name}' (seraph.plugins.yaml)",
                enabled=bool(entry.enabled and entry.memory_provider.enabled),
                config=entry.memory_provider,
            )
        )
    return descriptors


def sync_mcp_memory_providers(
    client: McpHostClient | None,
    *,
    path: Path | None = None,
) -> list[str]:
    descriptors = load_mcp_memory_provider_descriptors(path)
    active_names = {desc.server_name for desc in descriptors if desc.enabled}
    for name, adapter in list(_REGISTERED_MEMORY_PROVIDER_ADAPTERS.items()):
        if getattr(adapter, "provider_kind", None) == MCP_MEMORY_PROVIDER_KIND and name not in active_names:
            unregister_memory_provider_adapter(name)
    registered: list[str] = []
    for desc in descriptors:
        if not desc.enabled:
            continue
        register_memory_provider_adapter(
            McpMemoryProviderAdapter(
                server_name=desc.server_name,
                config=desc.config,
                client=client,
            )
        )
        registered.append(desc.server_name)
    return registered

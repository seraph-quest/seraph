"""Reviewed and operator-pinned read-only classification for MCP tools (#1740, Slice 2).

Every MCP tool defaults (fails closed) to ``kind="send"``, ``effect="external_write"``,
and ``approval="ask_every_time"`` unless it is explicitly verified as ``read`` by:

1. The immutable SHA-256 reviewed registry ``REVIEWED_READ_ONLY_MCP_TOOLS``, keyed by
   exact ``(server_id, tool_name, schema_digest)`` where ``schema_digest`` is computed
   under ``seraph.mcp_tool_pin.v1`` (``compute_mcp_tool_schema_digest``); OR
2. An explicit operator-owned read-only pin stored under ``operator_read_pins`` in the
   server's config entry, matching both the exact live tool ``schema_digest`` AND the
   canonical SHA-256 digest of the server's configured URL.

Any unclassified, drifted, renamed, duplicate, unshowable, or confusable (look-alike)
tool fails closed to ``send`` / ``ask_every_time``.

This module is pure: no I/O, no clock, no network, and no process-wide mutable state.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import hmac
import json
import re
from types import MappingProxyType
from typing import Any, Mapping
import unicodedata

from src.connectors.manifest import (
    MAX_MCP_TOOL_NAME,
    MCP_SEND_APPROVAL,
    _REFUSED_TEXT_CATEGORIES,
)
from src.connectors.sender import _look_alike

MCP_TOOL_PIN_SCHEMA_VERSION = "seraph.mcp_tool_pin.v1"
_SHA256_HEX_RE = re.compile(r"^[a-f0-9]{64}\Z")


class McpToolKind(str, Enum):
    READ = "read"
    SEND = "send"


class McpToolEffect(str, Enum):
    READ_ONLY = "read_only"
    EXTERNAL_WRITE = "external_write"


class McpToolApproval(str, Enum):
    READ_GRANT = "read_grant"
    ASK_EVERY_TIME = MCP_SEND_APPROVAL


class McpClassificationSource(str, Enum):
    REVIEWED_REGISTRY = "reviewed_registry"
    OPERATOR_READ_PIN = "operator_read_pin"
    DEFAULT_SEND = "default_send"


class McpStoreSource(str, Enum):
    OPERATOR_JSON = "operator_json"
    PACK_MANAGED = "pack_managed"
    SERAPH_MCP_HOST = "seraph_mcp_host"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class McpToolClassification:
    """Typed classification decision for one discovered MCP tool."""

    kind: McpToolKind
    effect: McpToolEffect
    approval: McpToolApproval
    source: McpClassificationSource
    schema_digest: str | None = None
    reason: str | None = None

    @property
    def is_read_only(self) -> bool:
        return self.kind is McpToolKind.READ


# Immutable SHA-256 reviewed registry mapping
# ``(server_id, server_url_digest, tool_name, schema_digest) -> McpToolKind.READ``.
# Entries must only be added after explicit code review of both the verified server
# URL digest and the exact pinned ``seraph.mcp_tool_pin.v1`` tool schema digest.
REVIEWED_READ_ONLY_MCP_TOOLS: Mapping[tuple[str, str, str, str], McpToolKind] = MappingProxyType({})


def _is_valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.fullmatch(value))


def is_tool_name_showable(tool_name: str) -> bool:
    """Whether ``tool_name`` is bounded, non-blank, and free of refused Unicode categories."""
    if not isinstance(tool_name, str):
        return False
    if not (0 < len(tool_name) <= MAX_MCP_TOOL_NAME) or not tool_name.strip():
        return False
    return all(unicodedata.category(char) not in _REFUSED_TEXT_CATEGORIES for char in tool_name)


def compute_mcp_server_url_digest(url: str) -> str:
    """Compute a canonical SHA-256 digest binding an operator read pin to one server URL."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("MCP server URL must be a non-empty string")
    payload = {
        "schema_version": MCP_TOOL_PIN_SCHEMA_VERSION,
        "server_url": url.strip(),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def resolve_mcp_store_source(config: Mapping[str, Any] | None) -> McpStoreSource:
    """Map legacy ``MCPManager._config[name]['source']`` to explicit store source enum.

    Fails closed to ``McpStoreSource.UNKNOWN`` for any unrecognized source value so
    unknown/future sources are never treated as operator-editable or read-pin-eligible.
    """
    raw = config.get("source") if isinstance(config, Mapping) else None
    if raw is None or raw == "manual":
        return McpStoreSource.OPERATOR_JSON
    if raw == "extension":
        return McpStoreSource.PACK_MANAGED
    if raw == "seraph_mcp_host":
        return McpStoreSource.SERAPH_MCP_HOST
    return McpStoreSource.UNKNOWN


def _fail_closed(schema_digest: str | None, reason: str) -> McpToolClassification:
    return McpToolClassification(
        kind=McpToolKind.SEND,
        effect=McpToolEffect.EXTERNAL_WRITE,
        approval=McpToolApproval.ASK_EVERY_TIME,
        source=McpClassificationSource.DEFAULT_SEND,
        schema_digest=schema_digest,
        reason=reason,
    )


def _match_operator_read_pin(
    *,
    tool_name: str,
    schema_digest: str,
    server_config: Mapping[str, Any] | None,
) -> bool:
    if not isinstance(server_config, Mapping):
        return False
    # Operator read pins apply only to operator-owned/self-hosted servers (operator_json).
    if resolve_mcp_store_source(server_config) is not McpStoreSource.OPERATOR_JSON:
        return False
    raw_pins = server_config.get("operator_read_pins")
    if not isinstance(raw_pins, Mapping):
        return False
    pin = raw_pins.get(tool_name)
    if not isinstance(pin, Mapping):
        return False
    pinned_digest = pin.get("schema_digest")
    pinned_url_digest = pin.get("server_url_digest")
    if not _is_valid_sha256(pinned_digest) or not _is_valid_sha256(pinned_url_digest):
        return False
    server_url = server_config.get("url")
    if not isinstance(server_url, str) or not server_url.strip():
        return False
    expected_url_digest = compute_mcp_server_url_digest(server_url)
    if not hmac.compare_digest(str(pinned_url_digest), expected_url_digest):
        return False
    pinned_url = pin.get("server_url")
    if pinned_url is not None and (not isinstance(pinned_url, str) or pinned_url.strip() != server_url.strip()):
        return False
    return hmac.compare_digest(str(pinned_digest), schema_digest)


def classify_mcp_tool(
    *,
    server_id: str,
    tool_name: str,
    schema_digest: str | None,
    server_config: Mapping[str, Any] | None = None,
    schema_drifted: bool = False,
    duplicate: bool = False,
    reviewed_registry: Mapping[tuple[str, str, str, str], McpToolKind | str] | None = None,
) -> McpToolClassification:
    """Classify one MCP tool; fails closed to ``send`` / ``ask_every_time`` on any anomaly."""
    if not isinstance(server_id, str) or not server_id.strip():
        return _fail_closed(None, "invalid_server_id")
    if duplicate:
        return _fail_closed(schema_digest if _is_valid_sha256(schema_digest) else None, "duplicate_tool_name")
    if not is_tool_name_showable(tool_name):
        return _fail_closed(schema_digest if _is_valid_sha256(schema_digest) else None, "unshowable_tool_name")
    if _look_alike(tool_name):
        return _fail_closed(schema_digest if _is_valid_sha256(schema_digest) else None, "confusable_tool_name")
    if schema_drifted:
        return _fail_closed(schema_digest if _is_valid_sha256(schema_digest) else None, "schema_drifted")
    if not _is_valid_sha256(schema_digest):
        return _fail_closed(None, "missing_or_invalid_schema_digest")

    assert isinstance(schema_digest, str)
    server_url = server_config.get("url") if isinstance(server_config, Mapping) else None
    url_digest = (
        compute_mcp_server_url_digest(server_url)
        if isinstance(server_url, str) and server_url.strip()
        else None
    )
    registry = REVIEWED_READ_ONLY_MCP_TOOLS if reviewed_registry is None else reviewed_registry
    reviewed_kind = (
        registry.get((server_id, url_digest, tool_name, schema_digest))
        if url_digest is not None
        else None
    )
    if reviewed_kind == McpToolKind.READ or reviewed_kind == McpToolKind.READ.value:
        return McpToolClassification(
            kind=McpToolKind.READ,
            effect=McpToolEffect.READ_ONLY,
            approval=McpToolApproval.READ_GRANT,
            source=McpClassificationSource.REVIEWED_REGISTRY,
            schema_digest=schema_digest,
        )

    if _match_operator_read_pin(
        tool_name=tool_name,
        schema_digest=schema_digest,
        server_config=server_config,
    ):
        return McpToolClassification(
            kind=McpToolKind.READ,
            effect=McpToolEffect.READ_ONLY,
            approval=McpToolApproval.READ_GRANT,
            source=McpClassificationSource.OPERATOR_READ_PIN,
            schema_digest=schema_digest,
        )

    return _fail_closed(schema_digest, "unclassified")


__all__ = [
    "MCP_TOOL_PIN_SCHEMA_VERSION",
    "McpClassificationSource",
    "McpStoreSource",
    "McpToolApproval",
    "McpToolClassification",
    "McpToolEffect",
    "McpToolKind",
    "REVIEWED_READ_ONLY_MCP_TOOLS",
    "classify_mcp_tool",
    "compute_mcp_server_url_digest",
    "is_tool_name_showable",
    "resolve_mcp_store_source",
]

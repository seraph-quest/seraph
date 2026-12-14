"""MCP-backed connector cards (#1309, slice 6; design §5).

An installed MCP server shows as a card in Settings → Accounts, next to the
native connectors. The card is a view, not a new path:

* its manifest (``provider_kind: mcp``) is generated here from the server's
  config entry and the tools it listed, and checked by the same closed
  validator as every manifest (``manifest.validate_manifest``). It is not a
  reviewed provider: it is never in ``CONNECTOR_PROVIDERS``, the composition
  profile or the connectors seam;
* each tool is a ``read`` only when the installed pack classifies it so
  (``tool_kinds`` in the server entry); any other tool is a ``send`` that asks
  every time (design question 13);
* installing a card writes the server entry only, turned off and with an empty
  allow list: no grant, approval or vault row, no connection and no change to
  the agent's tools;
* turning it on connects the server through the existing
  ``MCPManager.connect`` (the external-adapters seam, endpoint policy and
  credential resolution decide, exactly as today) and allows no tool;
* choosing tools writes the allow list (``MCPManager.set_allowed_tools``).
  Allowed tools reach the agent through the existing approval, audit and
  secret-ref wrappers and the external-adapters admission; a send among them
  asks every time (``tools.approval._card_send_always_asks``).

Pure apart from reading the process ``mcp_manager``: no clock, timer, task or
network of its own.
"""
from __future__ import annotations

import re
from typing import Any
import unicodedata

from src.connectors.manifest import (MAX_DISPLAY_NAME, MAX_MCP_TOOLS, MAX_MCP_TOOL_NAME, MCP_DATA_CLASS,
                                     MCP_SEND_APPROVAL, SCHEMA, ConnectorManifest, ConnectorManifestInvalid,
                                     validate_manifest)
from src.connectors.manifest import _REFUSED_TEXT_CATEGORIES

AUTH_METHOD = "mcp"
# Card states, in the design §5 order.
STATE_OFF = "installed_off"
STATE_NO_TOOLS = "on_no_tools"
STATE_ON = "on"
STATE_DOWN = "server_down"

_SLUG = re.compile(r"[^a-z0-9_]+")


def _shown_plainly(value: str) -> bool:
    """The validator's free-text rule: no control, format, separator, private or unassigned character."""
    return all(unicodedata.category(char) not in _REFUSED_TEXT_CATEGORIES for char in value)


def _slug(value: str) -> str:
    slug = _SLUG.sub("_", value.lower()).strip("_")
    slug = re.sub(r"_+", "_", slug)
    if not slug or not slug[0].isalpha():
        slug = "x" + slug
    return slug


def connector_id_for(server_name: str) -> str:
    """A manifest id for one server name: ``mcp_<slug>``, at most 48 characters."""
    return ("mcp_" + _slug(server_name))[:48].rstrip("_")


def _plain(value: str, limit: int, fallback: str) -> str:
    text = "".join(char for char in value if _shown_plainly(char)).strip()[:limit].strip()
    return text or fallback


def tool_kind(config: dict[str, Any] | None, tool_name: str) -> str:
    """``read`` only when the installed pack classifies the tool so; otherwise ``send`` (the safe side)."""
    kinds = config.get("tool_kinds") if isinstance(config, dict) else None
    return "read" if isinstance(kinds, dict) and kinds.get(tool_name) == "read" else "send"


def generate_manifest(server_name: str, config: dict[str, Any] | None, tool_names: list[str]) -> dict[str, Any]:
    """The ``provider_kind: mcp`` manifest for one installed server and the tools it listed."""
    connector_id = connector_id_for(server_name)
    config = config if isinstance(config, dict) else {}
    display = config.get("extension_display_name") or server_name
    capabilities: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for tool in sorted(dict.fromkeys(name for name in tool_names if isinstance(name, str) and name))[:MAX_MCP_TOOLS]:
        if len(tool) > MAX_MCP_TOOL_NAME or not tool.strip() or not _shown_plainly(tool):
            # A name the card cannot show plainly is left off the card; it is still never allowed.
            continue
        base = f"{connector_id}.{_slug(tool)}"[:90]
        capability_id, suffix = base, 2
        while capability_id in used_ids:
            capability_id, suffix = f"{base}_{suffix}", suffix + 1
        used_ids.add(capability_id)
        kind = tool_kind(config, tool)
        capability: dict[str, Any] = {"id": capability_id, "kind": kind, "auth_method": AUTH_METHOD, "scopes": [],
                                      "data_classes": [MCP_DATA_CLASS], "tool": tool}
        if kind == "send":
            capability.update(effect="external_write", approval=MCP_SEND_APPROVAL)
        capabilities.append(capability)
    return {"schema": SCHEMA, "connector_id": connector_id, "version": 1,
            "display_name": _plain(str(display), MAX_DISPLAY_NAME, connector_id), "provider_kind": "mcp",
            "auth_methods": [{"id": AUTH_METHOD, "kind": "mcp_server", "scopes": [], "revoke": {"supported": False}}],
            "egress": [], "data_classes": [MCP_DATA_CLASS] if capabilities else [], "capabilities": capabilities}


def card_state(*, enabled: bool, connected: bool, allowed: int) -> str:
    if not enabled:
        return STATE_OFF
    if not connected:
        return STATE_DOWN
    return STATE_ON if allowed else STATE_NO_TOOLS


def build_card(server_name: str, manager: Any) -> dict[str, Any]:
    """One card: its state, the generated manifest (validated) and each tool with its kind and whether it is allowed."""
    config = manager.server_config(server_name) or {}
    connected = manager.is_connected(server_name)
    discovered = [str(getattr(tool, "name", "")) for tool in manager.get_discovered_server_tools(server_name)]
    manifest_value = generate_manifest(server_name, config, discovered)
    manifest: ConnectorManifest = validate_manifest(manifest_value)
    allow_list = manager.allowed_tool_names(server_name)
    managed = allow_list is not None
    tools = []
    for capability in manifest.capabilities:
        allowed = capability.tool in allow_list if managed else connected
        tools.append({"name": capability.tool, "kind": capability.kind, "allowed": bool(allowed)})
    allowed_count = sum(1 for tool in tools if tool["allowed"])
    enabled = bool(config.get("enabled", True))
    return {
        "server": server_name,
        "connector_id": manifest.connector_id,
        "display_name": manifest.display_name,
        "state": card_state(enabled=enabled, connected=connected, allowed=allowed_count),
        "enabled": enabled,
        "connected": connected,
        # The card manages the allow list; a server without one keeps every tool, as before #1309 S6.
        "card_managed": managed,
        "sends_always_ask": managed,
        "packaged": config.get("source") == "extension",
        "package": config.get("extension_display_name") if config.get("source") == "extension" else None,
        "allowed_count": allowed_count,
        "tools": tools,
        "manifest": manifest.summary(),
    }


def list_cards(manager: Any) -> list[dict[str, Any]]:
    cards = []
    for name in sorted(manager.get_server_names()):
        try:
            cards.append(build_card(name, manager))
        except ConnectorManifestInvalid:
            # A generated manifest that fails the closed schema is a bug here, never shown half-built.
            continue
    return cards


__all__ = ["AUTH_METHOD", "STATE_DOWN", "STATE_NO_TOOLS", "STATE_OFF", "STATE_ON", "build_card", "card_state",
           "connector_id_for", "generate_manifest", "list_cards", "tool_kind"]

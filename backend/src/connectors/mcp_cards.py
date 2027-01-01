"""MCP-backed connector cards (#1309, slice 6; design §5).

An installed MCP server shows as a card in Settings → Accounts, next to the
native connectors. The card is a view, not a new path:

* its manifest (``provider_kind: mcp``) is generated here from the server's
  config entry and the tools it listed, and checked by the same closed
  validator as every manifest (``manifest.validate_manifest``). It is not a
  reviewed provider: it is never in ``CONNECTOR_PROVIDERS``, the composition
  profile or the connectors seam;
* every tool is a ``send`` that asks every time: nothing Seraph has says what
  a server's tool does, and the server's own word is not enough (design
  question 13). The validator also accepts ``read`` capabilities for a
  classification a reviewed source may write later; nothing writes one today;
* a tool whose name the card cannot show plainly, or whose name the server
  lists more than once (two tools that sanitise to the same name), is left off
  the card, can never be allowed and, on a card-managed server, never reaches
  the agent;
* a tool whose name can pass for letters of another script (confusable, e.g.
  a Cyrillic а drawn like the Latin a, #1553 carry-over) is left off the card
  like a collided name: the card cannot show it faithfully, so it is counted
  in ``left_off.look_alike`` and, if the config allows it anyway, refused at
  its next call (``tools.mcp_manager.card_tool_refusal``);
* installing a card writes the server entry only, turned off and with an empty
  allow list: no grant, approval or vault row, no connection and no change to
  the agent's tools;
* turning it on connects the server through the existing
  ``MCPManager.connect`` (the external-adapters seam, endpoint policy and
  credential resolution decide, exactly as today) and allows no tool;
* choosing tools writes the allow list (``MCPManager.set_allowed_tools``).
  Allowed tools reach the agent through the existing approval, audit and
  secret-ref wrappers and the external-adapters admission; each of them
  asks every time and stops at the next call once it is taken off the list
  (``tools.approval._card_always_asks``, ``_refuse_card_tool_not_allowed``).

Pure apart from reading the process ``mcp_manager``: no clock, timer, task or
network of its own.
"""
from __future__ import annotations

import re
from typing import Any, Mapping
import unicodedata
from urllib.parse import urlsplit, urlunsplit

from src.connectors.manifest import (MAX_DISPLAY_NAME, MAX_MCP_TOOLS, MAX_MCP_TOOL_NAME, MCP_DATA_CLASS,
                                     MCP_SEND_APPROVAL, SCHEMA, ConnectorManifest, ConnectorManifestInvalid,
                                     validate_manifest)
from src.connectors.manifest import _REFUSED_TEXT_CATEGORIES
from src.connectors.mcp_classification import (
    McpStoreSource,
    McpToolClassification,
    McpToolKind,
    classify_mcp_tool,
    resolve_mcp_store_source,
)
from src.connectors.sender import _look_alike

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


def _safe_display_url(raw: Any) -> str:
    """Return an endpoint URL without userinfo, query string, or fragment."""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if not parts.scheme or not parts.hostname:
        return ""
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        return ""
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _plain(value: str, limit: int, fallback: str) -> str:
    text = "".join(char for char in value if _shown_plainly(char)).strip()[:limit].strip()
    return text or fallback


# Card states beyond design §5: the external-adapters seam deferred the server (MCP is off in this setup).
STATE_OFF_IN_SETUP = "off_in_setup"


def shown_plainly(tool: str) -> bool:
    """Whether the card can show this tool name: bounded, not blank, no control, format or separator character."""
    return 0 < len(tool) <= MAX_MCP_TOOL_NAME and bool(tool.strip()) and _shown_plainly(tool)


def card_tool_names(tool_names: list[str]) -> list[str]:
    """The names the card shows: shown plainly, not confusable, and listed exactly once, sorted."""
    counts: dict[str, int] = {}
    for name in tool_names:
        if isinstance(name, str):
            counts[name] = counts.get(name, 0) + 1
    return sorted(name for name, count in counts.items()
                  if count == 1 and shown_plainly(name) and not _look_alike(name))[:MAX_MCP_TOOLS]


def generate_manifest(
    server_name: str,
    config: dict[str, Any] | None,
    tool_names: list[str],
    *,
    tool_classifications: Mapping[str, McpToolClassification] | None = None,
) -> dict[str, Any]:
    """The ``provider_kind: mcp`` manifest for one installed server and the tools it listed."""
    connector_id = connector_id_for(server_name)
    config = config if isinstance(config, dict) else {}
    display = config.get("extension_display_name") or server_name
    capabilities: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for tool in card_tool_names(tool_names):
        base = f"{connector_id}.{_slug(tool)}"[:90]
        capability_id, suffix = base, 2
        while capability_id in used_ids:
            capability_id, suffix = f"{base}_{suffix}", suffix + 1
        used_ids.add(capability_id)
        classification = tool_classifications.get(tool) if tool_classifications is not None else None
        if classification is not None and classification.kind is McpToolKind.READ:
            capabilities.append({"id": capability_id, "kind": McpToolKind.READ.value, "auth_method": AUTH_METHOD,
                                 "scopes": [], "data_classes": [MCP_DATA_CLASS], "tool": tool})
        else:
            capabilities.append({"id": capability_id, "kind": McpToolKind.SEND.value, "auth_method": AUTH_METHOD,
                                 "scopes": [], "data_classes": [MCP_DATA_CLASS], "tool": tool,
                                 "effect": "external_write", "approval": MCP_SEND_APPROVAL})
    return {"schema": SCHEMA, "connector_id": connector_id, "version": 1,
            "display_name": _plain(str(display), MAX_DISPLAY_NAME, connector_id), "provider_kind": "mcp",
            "auth_methods": [{"id": AUTH_METHOD, "kind": "mcp_server", "scopes": [], "revoke": {"supported": False}}],
            "egress": [], "data_classes": [MCP_DATA_CLASS] if capabilities else [], "capabilities": capabilities}


def card_state(*, enabled: bool, connected: bool, allowed: int, deferred: bool = False) -> str:
    if not enabled:
        return STATE_OFF
    if deferred:
        return STATE_OFF_IN_SETUP
    if not connected:
        return STATE_DOWN
    return STATE_ON if allowed else STATE_NO_TOOLS


def build_card(server_name: str, manager: Any) -> dict[str, Any]:
    """One card: its state, the generated manifest (validated) and each tool with its kind and whether it is allowed."""
    config = manager.server_config(server_name) or {}
    connected = manager.is_connected(server_name)
    discovered = [str(getattr(tool, "name", "")) for tool in manager.get_discovered_server_tools(server_name)]
    allow_list = manager.allowed_tool_names(server_name)
    managed = allow_list is not None
    drifts = list(getattr(manager, "detect_tool_schema_drift", lambda _name: [])(server_name))
    drift_by_tool = {drift.tool_name: drift for drift in drifts}
    pinned_digests = dict(getattr(manager, "allowed_tool_digests", lambda _name: {})(server_name))
    current_digest_fn = getattr(manager, "tool_current_digest", lambda _server, _tool: None)
    counts: dict[str, int] = {}
    for name in discovered:
        counts[name] = counts.get(name, 0) + 1
    tool_classifications: dict[str, McpToolClassification] = {}
    for tool_name in card_tool_names(discovered):
        drift = drift_by_tool.get(tool_name)
        schema_drifted = drift is not None
        current_digest = drift.current_digest if drift is not None else current_digest_fn(server_name, tool_name)
        tool_classifications[tool_name] = classify_mcp_tool(
            server_id=server_name,
            tool_name=tool_name,
            schema_digest=current_digest,
            server_config=config,
            schema_drifted=schema_drifted,
            duplicate=counts.get(tool_name, 0) > 1,
        )
    manifest_value = generate_manifest(server_name, config, discovered, tool_classifications=tool_classifications)
    manifest: ConnectorManifest = validate_manifest(manifest_value)
    tools = []
    for capability in manifest.capabilities:
        tool_name = capability.tool or ""
        drift = drift_by_tool.get(tool_name)
        schema_drifted = drift is not None
        pinned_digest = drift.pinned_digest if drift is not None else pinned_digests.get(tool_name)
        current_digest = drift.current_digest if drift is not None else current_digest_fn(server_name, tool_name)
        allowed = (tool_name in allow_list and not schema_drifted) if managed else connected
        classification = tool_classifications.get(tool_name) or classify_mcp_tool(
            server_id=server_name,
            tool_name=tool_name,
            schema_digest=current_digest,
            server_config=config,
            schema_drifted=schema_drifted,
            duplicate=counts.get(tool_name, 0) > 1,
        )
        tools.append({
            "name": tool_name,
            "kind": classification.kind.value,
            "effect": classification.effect.value,
            "approval": classification.approval.value,
            "classification_source": classification.source.value,
            "allowed": bool(allowed),
            "schema_drifted": bool(schema_drifted),
            "pinned_digest": pinned_digest,
            "current_digest": current_digest,
            "requires_reallow": bool(schema_drifted),
        })
    shown = {tool["name"] for tool in tools}
    # Left off the card: tools whose names collide (listed more than once), tools the card can't show plainly,
    # and tools whose names can pass for letters of another script (#1553 carry-over: confusable names).
    collided = sum(count for count in counts.values() if count > 1)
    confusable = sum(1 for name, count in counts.items()
                     if count == 1 and shown_plainly(name) and _look_alike(name))
    unshown = len(discovered) - len(shown) - collided - confusable
    # What the agent can use: a card-managed server exposes only allowed tools on the card; a server the card
    # does not manage still exposes every tool it listed, shown on the card or not.
    allowed_count = sum(1 for tool in tools if tool["allowed"]) if managed else (len(discovered) if connected else 0)
    enabled = bool(config.get("enabled", True))
    deferred = bool(getattr(manager, "is_seam_deferred", lambda _name: False)(server_name))
    store_source = resolve_mcp_store_source(config)
    headers = config.get("headers") if isinstance(config.get("headers"), dict) else None
    credential_configured = False
    inspect_headers = getattr(manager, "inspect_headers", None)
    if headers and callable(inspect_headers):
        try:
            missing_env, missing_vault, cred_sources = inspect_headers(headers)
            credential_configured = (
                not missing_env
                and not missing_vault
                and any(src in cred_sources for src in ("vault", "env"))
            )
        except Exception:
            credential_configured = False
    return {
        "server": server_name,
        "connector_id": manifest.connector_id,
        "display_name": manifest.display_name,
        "url": _safe_display_url(config.get("url")),
        "credential_configured": credential_configured,
        "state": card_state(enabled=enabled, connected=connected, allowed=allowed_count, deferred=deferred),
        "enabled": enabled,
        "connected": connected,
        # The card manages the allow list; a server without one keeps every tool, as before #1309 S6.
        "card_managed": managed,
        "sends_always_ask": managed,
        "packaged": config.get("source") == "extension",
        "package": config.get("extension_display_name") if config.get("source") == "extension" else None,
        "store_source": store_source.value,
        "editable": store_source is McpStoreSource.OPERATOR_JSON,
        "override_options_only": store_source is McpStoreSource.PACK_MANAGED,
        "allowed_count": allowed_count,
        "drifted_tools": [drift.to_dict() for drift in drifts],
        "left_off": {"name_collisions": collided, "unshowable": unshown, "look_alike": confusable},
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


__all__ = ["AUTH_METHOD", "STATE_DOWN", "STATE_NO_TOOLS", "STATE_OFF", "STATE_OFF_IN_SETUP", "STATE_ON", "build_card",
           "card_state", "card_tool_names", "connector_id_for", "generate_manifest", "list_cards", "shown_plainly"]

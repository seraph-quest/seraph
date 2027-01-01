"""Owner-scoped multi-device mesh inventory and targeted node dispatch."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.audit.formatting import _is_sensitive_key
from src.audit.runtime import log_integration_event
from src.auth.coach_phone import (
    list_coach_phone_pairings,
    list_coach_phone_pairings_for_principal,
)
from src.auth.service import AuthenticatedOperator
from src.extensions.node_adapters import NodeAdapterInventoryEntry, list_node_adapter_inventory
from src.extensions.paired_edge import (
    DEFAULT_NODE_EXTENSION_ID,
    DEFAULT_NODE_REFERENCE,
    PairingLifecycleState,
    current_pairing,
    list_pairings,
    parse_timestamp,
)
from src.extensions.registry import ExtensionRegistry, default_manifest_roots_for_workspace
from src.extensions.state import (
    ExtensionStateBusy,
    ExtensionStateRevisionConflict,
    connector_enabled_overrides,
    load_extension_state_payload,
    save_extension_state_payload,
    set_node_adapter_device_pairing_entry,
    set_node_adapter_pairing_entry,
)
from src.runtime_plugins.external_adapters import agent_tools_available
from src.tools.mcp_manager import mcp_manager
from src.tools.policy import get_current_mcp_policy_mode
from src.tools.sensitive_arguments import looks_secret_bearing, withheld_paths
from src.utils.background import run_in_tracked_thread
from src.utils.clock import get_clock

CORE_HOST_NODE_ID = "core-host"
BROWSER_EDGE_RELAY_SERVER: Literal["dsh-browser-agent"] = "dsh-browser-agent"
BROWSER_EDGE_RELAY_SITE_POLICY_NOTE = (
    "Seraph checks URL-bearing dispatch arguments with site_policy.py (blocking loopback and private addresses) "
    "and profile allowed_origins when configured; the macOS dsh-browser-agent extension enforces its own local browser rules."
)
DEFAULT_CORE_HOST_LABEL = "Seraph Core Host"
ONLINE_THRESHOLD = timedelta(minutes=5)
STALE_THRESHOLD = timedelta(minutes=30)
MAX_DISPATCH_ARGS_BYTES = 16 * 1024
MAX_DISPATCH_OUTPUT_CHARS = 8 * 1024
MAX_EDGE_MCP_SERVERS = 32
MAX_ADVERTISED_CAPABILITIES = 32
MAX_CAPABILITY_TOOLS = 32
MAX_PROMPT_MESH_CHARS = 1200
DISPATCH_TIMEOUT_SECONDS = 30.0

_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_CAPABILITY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_PRIVATE_PATH_RE = re.compile(
    r"(?:/(?:Users|private|tmp|var|home|etc|Volumes|opt|run|srv)/[^\s]+|~/?[^\s]+|[A-Za-z]:\\[^\s]+)"
)
_INLINE_SECRET_RE = re.compile(
    r"(?i)("
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|\bBearer\s+\S+"
    r"|\bvault://[^\s,\"']+"
    r"|\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}"
    r"|\bgh[po]_[A-Za-z0-9_]{16,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{16,}"
    r"|\bxox[bp]-[A-Za-z0-9-]{16,}"
    r")"
)


class MeshNodeKind(StrEnum):
    CORE_HOST = "core_host"
    DESKTOP_DAEMON = "desktop_daemon"
    COACH_PHONE = "coach_phone"
    NODE_ADAPTER = "node_adapter"


class MeshNodeStatus(StrEnum):
    ONLINE = "online"
    STALE = "stale"
    OFFLINE = "offline"
    REVOKED = "revoked"
    UNPAIRED = "unpaired"


class MeshPlatform(StrEnum):
    MACOS = "macos"
    LINUX = "linux"
    IOS = "ios"
    UNKNOWN = "unknown"


class MeshDispatchAction(StrEnum):
    PING = "ping"
    CAPABILITIES = "capabilities"
    MCP_TOOL = "mcp_tool"
    DESKTOP_RPC = "desktop_rpc"


_ALLOWED_DESKTOP_RPC_METHODS: frozenset[str] = frozenset({
    "desktop.read_tree",
    "desktop.perform_action",
    "desktop.frontmost_app",
})
_OPT_IN_DESKTOP_CAPABILITIES: frozenset[str] = frozenset({"desktop_control"})


class MeshDispatchStatus(StrEnum):
    COMPLETED = "completed"
    REFUSED = "refused"
    UNAVAILABLE = "unavailable"


class NodeCapabilityKind(StrEnum):
    MCP_SERVER = "mcp_server"
    CLI = "cli"
    BROWSER = "browser"
    DESKTOP_CONTROL = "desktop_control"
    VOICE = "voice"
    CONNECTOR = "connector"


class NodeCapabilityState(StrEnum):
    READY = "ready"
    NEEDS_AUTH = "needs_auth"
    NEEDS_SETUP = "needs_setup"
    OFFLINE = "offline"
    BLOCKED = "blocked"
    DISABLED = "disabled"


class NodeCapabilityRiskTier(StrEnum):
    READ_ONLY = "read_only"
    LOW_RISK_LOCAL = "low_risk_local"
    APPROVAL_REQUIRED = "approval_required"
    HIGH_RISK = "high_risk"


class NodeCapabilitySetupAction(StrEnum):
    OAUTH_ON_CORE = "oauth_on_core"
    CHECK_ON_NODE = "check_on_node"
    OPEN_NODE_CONFIG = "open_node_config"
    PAIR_NODE = "pair_node"
    INSTALL_PACK = "install_pack"


@dataclass(frozen=True)
class NodeCapability:
    id: str
    kind: NodeCapabilityKind
    target_node_id: str
    display_name: str
    state: NodeCapabilityState
    risk_tier: NodeCapabilityRiskTier
    auth_hint: str | None = None
    setup_action: NodeCapabilitySetupAction | None = None
    tools: tuple[str, ...] = ()
    checked_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "target_node_id": self.target_node_id,
            "display_name": self.display_name,
            "state": self.state.value,
            "risk_tier": self.risk_tier.value,
            "auth_hint": self.auth_hint,
            "setup_action": self.setup_action.value if self.setup_action is not None else None,
            "tools": list(self.tools),
            "checked_at": self.checked_at,
        }


class MeshError(RuntimeError):
    """Fail-closed domain error for mesh queries and targeted dispatch."""

    def __init__(self, code: str, status_code: int = 400) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class MeshNodeSummary:
    node_id: str
    label: str
    kind: MeshNodeKind
    platform: MeshPlatform
    status: MeshNodeStatus
    paired: bool
    revoked: bool
    can_dispatch: bool
    can_revoke: bool
    action_authority: bool
    capabilities: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    typed_capabilities: tuple[NodeCapability, ...] = ()
    last_seen_at: str | None = None
    degraded_state: str | None = None
    spool_count: int = 0
    spool_bytes: int = 0
    extension_id: str | None = None
    reference: str | None = None
    pairing_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "label": self.label,
            "kind": self.kind.value,
            "platform": self.platform.value,
            "status": self.status.value,
            "paired": self.paired,
            "revoked": self.revoked,
            "can_dispatch": self.can_dispatch,
            "can_revoke": self.can_revoke,
            "action_authority": self.action_authority,
            "capabilities": list(self.capabilities),
            "mcp_servers": list(self.mcp_servers),
            "typed_capabilities": [cap.to_dict() for cap in self.typed_capabilities],
            "last_seen_at": self.last_seen_at,
            "degraded_state": self.degraded_state,
            "spool_count": self.spool_count,
            "spool_bytes": self.spool_bytes,
            "extension_id": self.extension_id,
            "reference": self.reference,
            "pairing_id": self.pairing_id,
        }


@dataclass(frozen=True)
class DeviceMeshSnapshot:
    generated_at: str
    nodes: tuple[MeshNodeSummary, ...]
    online_count: int
    total_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "online_count": self.online_count,
            "total_count": self.total_count,
            "nodes": [node.to_dict() for node in self.nodes],
        }


@dataclass(frozen=True)
class MeshDispatchResult:
    node_id: str
    action: MeshDispatchAction
    status: MeshDispatchStatus
    checked_at: str
    node_status: MeshNodeStatus
    tool_name: str | None = None
    server_name: str | None = None
    output: str | None = None
    capabilities: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    reason_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "action": self.action.value,
            "status": self.status.value,
            "checked_at": self.checked_at,
            "node_status": self.node_status.value,
            "tool_name": self.tool_name,
            "server_name": self.server_name,
            "output": self.output,
            "capabilities": list(self.capabilities),
            "mcp_servers": list(self.mcp_servers),
            "reason_code": self.reason_code,
        }


def normalize_platform(raw: str | None) -> MeshPlatform:
    if not isinstance(raw, str):
        return MeshPlatform.UNKNOWN
    cleaned = raw.strip().lower()
    if cleaned in {"darwin", "macos", "mac", "osx"}:
        return MeshPlatform.MACOS
    if cleaned in {"linux", "gnu/linux"}:
        return MeshPlatform.LINUX
    if cleaned in {"ios", "iphone", "ipad"}:
        return MeshPlatform.IOS
    return MeshPlatform.UNKNOWN


def sanitize_edge_mcp_servers(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    seen: list[str] = []
    for item in raw:
        if type(item) is not str:
            continue
        cleaned = item.strip()
        if not _SERVER_NAME_RE.fullmatch(cleaned):
            continue
        if cleaned not in seen:
            seen.append(cleaned)
        if len(seen) >= MAX_EDGE_MCP_SERVERS:
            break
    return seen


def _sanitize_display_name(raw: Any, fallback: str) -> str:
    if not isinstance(raw, str):
        return fallback
    cleaned = "".join(ch for ch in raw.strip() if ch.isprintable())
    cleaned = " ".join(cleaned.split())
    if not cleaned or _INLINE_SECRET_RE.search(cleaned) or _PRIVATE_PATH_RE.search(cleaned):
        return fallback
    return cleaned[:80]


def _sanitize_prompt_field(raw: Any, fallback: str) -> str:
    """Sanitize a node/capability field before interpolating into a system prompt."""
    base = _sanitize_display_name(raw, fallback)
    # Strip prompt delimiters, markdown code/bracket chars, and section markers.
    scrubbed = base.replace("---", " ").replace("`", "").replace("[", "(").replace("]", ")")
    scrubbed = " ".join(scrubbed.split())
    return scrubbed[:80] if scrubbed else fallback


def sanitize_advertised_capabilities(raw: Any) -> list[dict[str, Any]]:
    """Sanitize daemon-advertised capability announcements (zero secrets/paths, bounded)."""
    if not isinstance(raw, (list, tuple)):
        return []
    sanitized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw:
        if len(sanitized) >= MAX_ADVERTISED_CAPABILITIES:
            break
        if isinstance(item, str):
            # Backwards compatibility for legacy string opt-ins (e.g. "desktop_control").
            token = item.strip()
            if token in _OPT_IN_DESKTOP_CAPABILITIES and "desktop:control" not in seen_ids:
                seen_ids.add("desktop:control")
                sanitized.append(
                    {
                        "id": "desktop:control",
                        "kind": NodeCapabilityKind.DESKTOP_CONTROL.value,
                        "display_name": "Desktop Control",
                        "state": NodeCapabilityState.READY.value,
                        "tools": [],
                    }
                )
            continue
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get("id")
        if type(raw_id) is not str:
            continue
        cap_id = raw_id.strip()
        if not _CAPABILITY_ID_RE.fullmatch(cap_id) or cap_id in seen_ids:
            continue
        raw_kind = item.get("kind")
        try:
            kind = NodeCapabilityKind(str(raw_kind).strip().lower())
        except ValueError:
            continue
        raw_state = item.get("state", NodeCapabilityState.READY.value)
        try:
            state = NodeCapabilityState(str(raw_state).strip().lower())
        except ValueError:
            state = NodeCapabilityState.READY
        display_name = _sanitize_display_name(item.get("display_name"), cap_id)
        tools: list[str] = []
        raw_tools = item.get("tools")
        if isinstance(raw_tools, (list, tuple)):
            for raw_tool in raw_tools:
                if type(raw_tool) is not str:
                    continue
                clean_tool = raw_tool.strip()
                if _TOOL_NAME_RE.fullmatch(clean_tool) and clean_tool not in tools:
                    tools.append(clean_tool)
                if len(tools) >= MAX_CAPABILITY_TOOLS:
                    break
        seen_ids.add(cap_id)
        sanitized.append(
            {
                "id": cap_id,
                "kind": kind.value,
                "display_name": display_name,
                "state": state.value,
                "tools": tools,
            }
        )
    return sanitized


def resolve_core_host_label() -> str:
    """Return the operator-facing label for ``core-host`` (settings override -> hostname -> fallback)."""
    configured = str(getattr(settings, "core_host_label", "") or "").strip()
    if configured:
        return _sanitize_display_name(configured, DEFAULT_CORE_HOST_LABEL)
    try:
        hostname = socket.gethostname().strip()
    except OSError:
        hostname = ""
    if hostname.lower().endswith(".local"):
        hostname = hostname[:-6]
    if hostname and hostname.lower() not in {"localhost", "127.0.0.1", "::1"}:
        return _sanitize_display_name(hostname, DEFAULT_CORE_HOST_LABEL)
    return DEFAULT_CORE_HOST_LABEL


def _server_tool_names(server_name: str) -> tuple[str, ...]:
    try:
        tools = mcp_manager.get_server_tools(server_name)
    except Exception:
        return ()
    names: list[str] = []
    for candidate in tools:
        raw_name = str(getattr(candidate, "name", "") or "").strip()
        if raw_name and _TOOL_NAME_RE.fullmatch(raw_name) and raw_name not in names:
            names.append(raw_name)
        if len(names) >= MAX_CAPABILITY_TOOLS:
            break
    return tuple(names)


def _core_github_cli_capability(core_label: str, checked_at: str | None) -> NodeCapability:
    """Static, subprocess-free readiness check for GitHub CLI (``gh``) on core-host."""
    from src.integrations.github_cli import GH_CANDIDATE_PATHS

    gh_installed = any(os.path.isfile(path) and os.access(path, os.X_OK) for path in GH_CANDIDATE_PATHS)
    if not gh_installed:
        return NodeCapability(
            id="cli:github",
            kind=NodeCapabilityKind.CLI,
            target_node_id=CORE_HOST_NODE_ID,
            display_name="GitHub CLI (gh)",
            state=NodeCapabilityState.NEEDS_SETUP,
            risk_tier=NodeCapabilityRiskTier.READ_ONLY,
            auth_hint=f"Install GitHub CLI ('gh') and run 'gh auth login' on {core_label}",
            setup_action=NodeCapabilitySetupAction.CHECK_ON_NODE,
            tools=("github_repo_summary",),
            checked_at=checked_at,
        )

    gh_config_dir = os.environ.get("GH_CONFIG_DIR", "").strip()
    if not gh_config_dir:
        gh_config_dir = os.path.join(os.path.expanduser("~"), ".config", "gh")
    hosts_file = os.path.join(gh_config_dir, "hosts.yml")
    if os.path.isfile(hosts_file) and os.path.getsize(hosts_file) > 0:
        return NodeCapability(
            id="cli:github",
            kind=NodeCapabilityKind.CLI,
            target_node_id=CORE_HOST_NODE_ID,
            display_name="GitHub CLI (gh)",
            state=NodeCapabilityState.READY,
            risk_tier=NodeCapabilityRiskTier.READ_ONLY,
            auth_hint=None,
            setup_action=None,
            tools=("github_repo_summary",),
            checked_at=checked_at,
        )
    return NodeCapability(
        id="cli:github",
        kind=NodeCapabilityKind.CLI,
        target_node_id=CORE_HOST_NODE_ID,
        display_name="GitHub CLI (gh)",
        state=NodeCapabilityState.NEEDS_AUTH,
        risk_tier=NodeCapabilityRiskTier.READ_ONLY,
        auth_hint=f"Run 'gh auth login' on {core_label}",
        setup_action=NodeCapabilitySetupAction.CHECK_ON_NODE,
        tools=("github_repo_summary",),
        checked_at=checked_at,
    )


def _build_core_typed_capabilities(
    *,
    core_label: str,
    core_servers: Sequence[str],
    checked_at: str | None,
) -> tuple[NodeCapability, ...]:
    caps: list[NodeCapability] = []
    status_by_server: dict[str, dict[str, Any]] = {}
    try:
        for entry in mcp_manager.get_config():
            if isinstance(entry, dict) and isinstance(entry.get("name"), str):
                status_by_server[entry["name"]] = entry
    except Exception:
        status_by_server = {}

    for name in core_servers:
        raw_srv = status_by_server.get(name)
        srv_status: dict[str, Any] = raw_srv if isinstance(raw_srv, dict) else {}
        state_str = str(srv_status.get("status") or "").strip().lower()
        if state_str in {"error", "failed", "disconnected"}:
            cap_state = NodeCapabilityState.NEEDS_SETUP
            setup_action: NodeCapabilitySetupAction | None = NodeCapabilitySetupAction.OPEN_NODE_CONFIG
            auth_hint: str | None = f"Check MCP server '{name}' configuration on {core_label}"
        else:
            cap_state = NodeCapabilityState.READY
            setup_action = None
            auth_hint = None
        caps.append(
            NodeCapability(
                id=f"mcp:{name}",
                kind=NodeCapabilityKind.MCP_SERVER,
                target_node_id=CORE_HOST_NODE_ID,
                display_name=name,
                state=cap_state,
                risk_tier=NodeCapabilityRiskTier.APPROVAL_REQUIRED,
                auth_hint=auth_hint,
                setup_action=setup_action,
                tools=_server_tool_names(name),
                checked_at=checked_at,
            )
        )

    caps.append(_core_github_cli_capability(core_label, checked_at))

    # Static/local readiness checks only — zero subprocess execution, zero network probing.
    if not sys.platform.startswith("linux"):
        sandbox_state = NodeCapabilityState.DISABLED
        sandbox_hint: str | None = f"bwrap repo sandbox requires Linux (running on {sys.platform})"
        sandbox_action: NodeCapabilitySetupAction | None = NodeCapabilitySetupAction.CHECK_ON_NODE
    elif shutil.which("bwrap") and shutil.which("prlimit"):
        sandbox_state = NodeCapabilityState.READY
        sandbox_hint = None
        sandbox_action = None
    else:
        sandbox_state = NodeCapabilityState.NEEDS_SETUP
        sandbox_hint = f"Install bubblewrap ('bwrap') and 'prlimit' on {core_label} for isolated repo execution"
        sandbox_action = NodeCapabilitySetupAction.CHECK_ON_NODE
    caps.append(
        NodeCapability(
            id="sandbox:repo",
            kind=NodeCapabilityKind.CLI,
            target_node_id=CORE_HOST_NODE_ID,
            display_name="Repo Sandbox (bwrap)",
            state=sandbox_state,
            risk_tier=NodeCapabilityRiskTier.APPROVAL_REQUIRED,
            auth_hint=sandbox_hint,
            setup_action=sandbox_action,
            tools=(),
            checked_at=checked_at,
        )
    )

    caps.append(
        NodeCapability(
            id="work_board:core",
            kind=NodeCapabilityKind.CONNECTOR,
            target_node_id=CORE_HOST_NODE_ID,
            display_name="WorkBoard",
            state=NodeCapabilityState.READY,
            risk_tier=NodeCapabilityRiskTier.LOW_RISK_LOCAL,
            auth_hint=None,
            setup_action=None,
            tools=(),
            checked_at=checked_at,
        )
    )

    caps.append(
        NodeCapability(
            id="memory:entity_wiki",
            kind=NodeCapabilityKind.CONNECTOR,
            target_node_id=CORE_HOST_NODE_ID,
            display_name="Entity Wiki",
            state=NodeCapabilityState.READY,
            risk_tier=NodeCapabilityRiskTier.READ_ONLY,
            auth_hint=None,
            setup_action=None,
            tools=(),
            checked_at=checked_at,
        )
    )

    try:
        from src.model_fabric.configuration import (
            own_server_route_block_reason,
            read_model_fabric_configuration,
        )

        mf_config = read_model_fabric_configuration()
        own_setup = getattr(mf_config, "own_server", None)
        own_base_url = str(getattr(own_setup, "base_url", "") or "").strip()
        if not own_base_url:
            own_state = NodeCapabilityState.DISABLED
            own_hint: str | None = f"Configure an own-server endpoint in Settings on {core_label}"
            own_action: NodeCapabilitySetupAction | None = NodeCapabilitySetupAction.OPEN_NODE_CONFIG
        else:
            block_reason = own_server_route_block_reason(mf_config, "chat")
            if block_reason is None:
                own_state = NodeCapabilityState.READY
                own_hint = None
                own_action = None
            else:
                own_state = NodeCapabilityState.NEEDS_SETUP
                own_hint = f"Own-server chat route blocked ({block_reason}) on {core_label}"
                own_action = NodeCapabilitySetupAction.OPEN_NODE_CONFIG
    except Exception:
        own_state = NodeCapabilityState.NEEDS_SETUP
        own_hint = f"Unable to read own-server configuration on {core_label}"
        own_action = NodeCapabilitySetupAction.OPEN_NODE_CONFIG
    caps.append(
        NodeCapability(
            id="inference:own_server",
            kind=NodeCapabilityKind.CONNECTOR,
            target_node_id=CORE_HOST_NODE_ID,
            display_name="GPU / Own Model Server",
            state=own_state,
            risk_tier=NodeCapabilityRiskTier.READ_ONLY,
            auth_hint=own_hint,
            setup_action=own_action,
            tools=(),
            checked_at=checked_at,
        )
    )

    connector_specs = (
        (
            "connector:slack",
            "Slack",
            bool(getattr(settings, "slack_connector_enabled", False)),
            bool(str(getattr(settings, "slack_oauth_client_id", "") or "").strip()),
            bool(getattr(settings, "slack_connector_writes_enabled", False)),
        ),
        (
            "connector:m365",
            "Microsoft 365",
            bool(getattr(settings, "m365_connector_enabled", False)),
            bool(str(getattr(settings, "m365_oauth_client_id", "") or "").strip()),
            bool(getattr(settings, "m365_connector_writes_enabled", False)),
        ),
    )
    for cap_id, display_name, enabled, oauth_configured, writes_enabled in connector_specs:
        if not enabled:
            state = NodeCapabilityState.DISABLED
            hint = f"Enable {display_name} connector on {core_label}"
            action: NodeCapabilitySetupAction | None = NodeCapabilitySetupAction.OAUTH_ON_CORE
        elif not oauth_configured:
            state = NodeCapabilityState.NEEDS_AUTH
            hint = f"Configure {display_name} OAuth on {core_label}"
            action = NodeCapabilitySetupAction.OAUTH_ON_CORE
        else:
            state = NodeCapabilityState.READY
            hint = None
            action = None
        caps.append(
            NodeCapability(
                id=cap_id,
                kind=NodeCapabilityKind.CONNECTOR,
                target_node_id=CORE_HOST_NODE_ID,
                display_name=display_name,
                state=state,
                risk_tier=(
                    NodeCapabilityRiskTier.APPROVAL_REQUIRED
                    if writes_enabled
                    else NodeCapabilityRiskTier.READ_ONLY
                ),
                auth_hint=hint,
                setup_action=action,
                tools=(),
                checked_at=checked_at,
            )
        )
    return tuple(caps)


def _build_desktop_typed_capabilities(
    *,
    node_id: str,
    label: str,
    status: MeshNodeStatus,
    paired: bool,
    revoked: bool,
    effective_edge: Sequence[str],
    has_desktop_control: bool,
    daemon_desktop_control_reported: bool = False,
    raw_advertised_caps: Any,
    checked_at: str | None,
) -> tuple[NodeCapability, ...]:
    """Intersect desktop node advertisements with host-approved capabilities (fail closed)."""
    if not paired or revoked:
        return ()
    is_online = status is MeshNodeStatus.ONLINE
    caps: list[NodeCapability] = []
    seen_ids: set[str] = set()

    for server_name in effective_edge:
        cap_id = f"mcp:{server_name}"
        seen_ids.add(cap_id)
        caps.append(
            NodeCapability(
                id=cap_id,
                kind=NodeCapabilityKind.MCP_SERVER,
                target_node_id=node_id,
                display_name=server_name,
                state=NodeCapabilityState.READY if is_online else NodeCapabilityState.OFFLINE,
                risk_tier=NodeCapabilityRiskTier.APPROVAL_REQUIRED,
                auth_hint=None if is_online else f"Reconnect {label} daemon to use '{server_name}'",
                setup_action=None if is_online else NodeCapabilitySetupAction.CHECK_ON_NODE,
                tools=_server_tool_names(server_name),
                checked_at=checked_at,
            )
        )

    if has_desktop_control:
        seen_ids.add("desktop:control")
        caps.append(
            NodeCapability(
                id="desktop:control",
                kind=NodeCapabilityKind.DESKTOP_CONTROL,
                target_node_id=node_id,
                display_name="Desktop Control",
                state=NodeCapabilityState.READY if is_online else NodeCapabilityState.OFFLINE,
                risk_tier=NodeCapabilityRiskTier.HIGH_RISK,
                auth_hint=None if is_online else f"Start seraph-daemon on {label}",
                setup_action=None if is_online else NodeCapabilitySetupAction.CHECK_ON_NODE,
                tools=tuple(sorted(_ALLOWED_DESKTOP_RPC_METHODS)),
                checked_at=checked_at,
            )
        )
    elif daemon_desktop_control_reported:
        # Daemon advertised opt-in, but host has not authorized desktop_control_enabled.
        # Surface as NEEDS_SETUP without granting action_authority or RPC dispatch.
        seen_ids.add("desktop:control")
        caps.append(
            NodeCapability(
                id="desktop:control",
                kind=NodeCapabilityKind.DESKTOP_CONTROL,
                target_node_id=node_id,
                display_name="Desktop Control",
                state=NodeCapabilityState.NEEDS_SETUP,
                risk_tier=NodeCapabilityRiskTier.HIGH_RISK,
                auth_hint=f"Enable desktop control opt-in on host for {label}",
                setup_action=NodeCapabilitySetupAction.OPEN_NODE_CONFIG,
                tools=(),
                checked_at=checked_at,
            )
        )

    # Allow sanitized non-privileged node advertisements (voice/browser/cli) while
    # strictly rejecting unapproved MCP servers and never granting action_authority.
    for ann in sanitize_advertised_capabilities(raw_advertised_caps):
        cap_id = ann["id"]
        if cap_id in seen_ids:
            continue
        kind = NodeCapabilityKind(ann["kind"])
        if kind in (NodeCapabilityKind.MCP_SERVER, NodeCapabilityKind.DESKTOP_CONTROL, NodeCapabilityKind.CONNECTOR):
            # MCP servers must pass configured_edge_set intersection above;
            # desktop_control must pass explicit opt-in above; connectors are core-only.
            continue
        announced_state = NodeCapabilityState(ann["state"])
        effective_state = announced_state if is_online else NodeCapabilityState.OFFLINE
        seen_ids.add(cap_id)
        caps.append(
            NodeCapability(
                id=cap_id,
                kind=kind,
                target_node_id=node_id,
                display_name=ann["display_name"],
                state=effective_state,
                risk_tier=(
                    NodeCapabilityRiskTier.LOW_RISK_LOCAL
                    if kind is NodeCapabilityKind.VOICE
                    else NodeCapabilityRiskTier.APPROVAL_REQUIRED
                ),
                auth_hint=None if is_online else f"Reconnect {label} to check {ann['display_name']}",
                setup_action=None if is_online else NodeCapabilitySetupAction.CHECK_ON_NODE,
                tools=tuple(ann["tools"]),
                checked_at=checked_at,
            )
        )
    return tuple(caps)


def _utc_now(now: datetime | None = None) -> datetime:
    current = now if now is not None else get_clock().now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    normalized = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return normalized.isoformat().replace("+00:00", "Z")


def _status_from_last_seen(
    *,
    paired: bool,
    revoked: bool,
    last_seen_raw: str | None,
    now: datetime,
) -> MeshNodeStatus:
    if revoked:
        return MeshNodeStatus.REVOKED
    if not paired:
        return MeshNodeStatus.UNPAIRED
    parsed = parse_timestamp(last_seen_raw)
    if parsed is None:
        return MeshNodeStatus.OFFLINE
    age = now - parsed
    if age <= ONLINE_THRESHOLD:
        return MeshNodeStatus.ONLINE
    if age <= STALE_THRESHOLD:
        return MeshNodeStatus.STALE
    return MeshNodeStatus.OFFLINE


def _mcp_servers_by_location() -> tuple[list[str], list[str]]:
    core_servers: list[str] = []
    edge_servers: list[str] = []
    try:
        entries = mcp_manager.get_config()
    except Exception:
        return core_servers, edge_servers
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        name = entry.get("name")
        if type(name) is not str or not _SERVER_NAME_RE.fullmatch(name):
            continue
        location = mcp_manager.server_location(name)
        if location == "edge":
            edge_servers.append(name)
        else:
            core_servers.append(name)
    return sorted(core_servers), sorted(edge_servers)


def _load_node_inventory(state_payload: dict[str, Any]) -> list[NodeAdapterInventoryEntry]:
    state_by_id = state_payload.get("extensions")
    snapshot = ExtensionRegistry(
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    ).snapshot()
    return list_node_adapter_inventory(
        snapshot.list_contributions("node_adapters"),
        state_by_id=state_by_id if isinstance(state_by_id, dict) else None,
        enabled_overrides=connector_enabled_overrides(state_by_id if isinstance(state_by_id, dict) else None),
    )


def _safe_node_id(raw: str, fallback: str) -> str:
    cleaned = raw.strip()
    if cleaned and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", cleaned):
        return cleaned
    return fallback


def _safe_int(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


class BrowserEdgeRelayNodeSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    node_id: str
    label: str
    status: MeshNodeStatus
    platform: MeshPlatform
    paired: bool
    revoked: bool
    can_dispatch: bool
    browser_capability_state: NodeCapabilityState
    mcp_servers: list[str] = Field(default_factory=list)
    has_dsh_browser_agent: bool = False


class BrowserEdgeRelayStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    available: bool
    server_name: str = BROWSER_EDGE_RELAY_SERVER
    paired_browser_nodes: list[BrowserEdgeRelayNodeSummary] = Field(default_factory=list)
    kill_switch_active: bool = False
    profile_revoked: bool = False
    profile_state: str = "disabled"
    blocked_reason: str | None = None
    site_policy_note: str = BROWSER_EDGE_RELAY_SITE_POLICY_NOTE


class BrowserEdgeRelayDispatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    node_id: str = Field(min_length=1, max_length=128)
    tool_name: str = Field(min_length=1, max_length=128)
    server_name: Literal["dsh-browser-agent"] = BROWSER_EDGE_RELAY_SERVER
    arguments: dict[str, Any] = Field(default_factory=dict)
    confirmed: bool = False
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


def build_browser_edge_relay_status(
    owner: AuthenticatedOperator,
    *,
    kill_switch_active: bool,
    profile_revoked: bool,
    profile_state: str,
    now: datetime | None = None,
) -> BrowserEdgeRelayStatus:
    """Summarize paired edge nodes advertising ``NodeCapabilityKind.BROWSER`` (#1316)."""
    snapshot = build_device_mesh(owner, now=now)
    paired_browser_nodes: list[BrowserEdgeRelayNodeSummary] = []
    any_online = False
    any_online_ready = False
    for node in snapshot.nodes:
        if node.revoked or not node.paired:
            continue
        browser_cap = next(
            (cap for cap in node.typed_capabilities if cap.kind is NodeCapabilityKind.BROWSER),
            None,
        )
        if browser_cap is None:
            continue
        if node.status is MeshNodeStatus.ONLINE:
            any_online = True
        is_ready_online = (
            node.status is MeshNodeStatus.ONLINE
            and node.can_dispatch
            and browser_cap.state is NodeCapabilityState.READY
        )
        if is_ready_online:
            any_online_ready = True
        paired_browser_nodes.append(
            BrowserEdgeRelayNodeSummary(
                node_id=node.node_id,
                label=node.label,
                status=node.status,
                platform=node.platform,
                paired=node.paired,
                revoked=node.revoked,
                can_dispatch=node.can_dispatch,
                browser_capability_state=browser_cap.state,
                mcp_servers=list(node.mcp_servers),
                has_dsh_browser_agent=BROWSER_EDGE_RELAY_SERVER in node.mcp_servers,
            )
        )

    blocked_reason: str | None
    if profile_revoked:
        blocked_reason = "browser_profile_revoked"
    elif kill_switch_active:
        blocked_reason = "browser_profile_kill_switch_active"
    elif not paired_browser_nodes:
        blocked_reason = "no_paired_browser_edge_node"
    elif not any_online:
        blocked_reason = "browser_edge_node_offline"
    elif not any_online_ready:
        blocked_reason = "browser_edge_node_capability_not_ready"
    else:
        blocked_reason = None

    return BrowserEdgeRelayStatus(
        available=blocked_reason is None,
        server_name=BROWSER_EDGE_RELAY_SERVER,
        paired_browser_nodes=paired_browser_nodes,
        kill_switch_active=kill_switch_active,
        profile_revoked=profile_revoked,
        profile_state=profile_state,
        blocked_reason=blocked_reason,
        site_policy_note=BROWSER_EDGE_RELAY_SITE_POLICY_NOTE,
    )


def build_device_mesh(
    owner: AuthenticatedOperator,
    *,
    now: datetime | None = None,
) -> DeviceMeshSnapshot:
    """Build an owner-scoped snapshot of every device/node known to Seraph."""
    return _build_device_mesh_for_principal(
        owner_principal_id=owner.principal.principal_id,
        owner=owner,
        now=now,
    )


def _build_device_mesh_for_principal(
    *,
    owner_principal_id: str | None,
    owner: AuthenticatedOperator | None = None,
    now: datetime | None = None,
) -> DeviceMeshSnapshot:
    current_now = _utc_now(now)
    now_iso = _iso_utc(current_now)
    state_payload = load_extension_state_payload()
    core_servers, configured_edge_servers = _mcp_servers_by_location()
    configured_edge_set = set(configured_edge_servers)
    core_label = resolve_core_host_label()
    core_typed_caps = _build_core_typed_capabilities(
        core_label=core_label,
        core_servers=core_servers,
        checked_at=now_iso,
    )

    nodes: list[MeshNodeSummary] = [
        MeshNodeSummary(
            node_id=CORE_HOST_NODE_ID,
            label=core_label,
            kind=MeshNodeKind.CORE_HOST,
            platform=normalize_platform(sys.platform),
            status=MeshNodeStatus.ONLINE,
            paired=True,
            revoked=False,
            can_dispatch=True,
            can_revoke=False,
            action_authority=True,
            capabilities=("chat", "work_board", "mcp.core", "audit"),
            mcp_servers=tuple(core_servers),
            typed_capabilities=core_typed_caps,
            last_seen_at=now_iso,
        )
    ]

    if owner_principal_id:
        for item in _load_node_inventory(state_payload):
            is_default_desktop = (
                item.extension_id == DEFAULT_NODE_EXTENSION_ID
                and item.reference == DEFAULT_NODE_REFERENCE
            )
            if is_default_desktop:
                paired_entries = list_pairings(
                    state_payload,
                    extension_id=item.extension_id,
                    reference=item.reference,
                    name=item.name,
                )
                for entry, pairing_state in paired_entries:
                    entry_owner = str(entry.get("owner_principal_id") or "").strip()
                    if not entry_owner or entry_owner != owner_principal_id:
                        continue
                    revoked = (
                        bool(entry.get("revoked"))
                        or str(entry.get("pairing_state") or "") == "revoked"
                        or pairing_state.lifecycle is PairingLifecycleState.REVOKED
                    )
                    # Fail closed: only explicitly PAIRED lifecycle entries are
                    # considered paired (expired/unpaired must never be paired).
                    if entry.get("lifecycle") is not None or entry.get("pairing_state") is not None:
                        paired = not revoked and pairing_state.lifecycle is PairingLifecycleState.PAIRED
                    else:
                        paired = not revoked and bool(entry.get("paired_at"))
                    last_seen_raw = str(entry.get("last_seen_at") or "").strip() or None
                    status = _status_from_last_seen(
                        paired=paired,
                        revoked=revoked,
                        last_seen_raw=last_seen_raw,
                        now=current_now,
                    )
                    advertised = sanitize_edge_mcp_servers(entry.get("advertised_mcp_servers"))
                    node_id = _safe_node_id(
                        str(entry.get("device_id") or ""),
                        f"desktop:{item.name}",
                    )
                    # Fail closed: only explicitly advertised servers intersected with
                    # enabled host-configured edge servers (and matching target_node_id if pinned)
                    # are exposed on this node.
                    effective_edge = (
                        sorted(
                            srv
                            for srv in (set(advertised) & configured_edge_set)
                            if (pinned := mcp_manager.server_target_node_id(srv)) is None
                            or pinned == node_id
                        )
                        if paired
                        else []
                    )
                    base_caps = list(item.capabilities) or ["media.ingest"]
                    raw_opt_in_caps = entry.get("advertised_capabilities")
                    # Host-authoritative desktop_control_enabled ONLY; never granted
                    # from daemon-reported heartbeat telemetry alone.
                    has_desktop_control = (
                        paired
                        and not revoked
                        and bool(entry.get("desktop_control_enabled"))
                    )
                    daemon_desktop_reported = (
                        paired
                        and not revoked
                        and bool(entry.get("daemon_desktop_control_reported"))
                    )
                    if has_desktop_control and "desktop_control" not in base_caps:
                        base_caps.append("desktop_control")
                    label = _sanitize_display_name(
                        entry.get("label") or item.name,
                        "Desktop Daemon",
                    )
                    last_seen_iso = _iso_utc(parse_timestamp(last_seen_raw))
                    typed_caps = _build_desktop_typed_capabilities(
                        node_id=node_id,
                        label=label,
                        status=status,
                        paired=paired,
                        revoked=revoked,
                        effective_edge=effective_edge,
                        has_desktop_control=has_desktop_control,
                        daemon_desktop_control_reported=daemon_desktop_reported,
                        raw_advertised_caps=raw_opt_in_caps,
                        checked_at=last_seen_iso,
                    )
                    nodes.append(
                        MeshNodeSummary(
                            node_id=node_id,
                            label=label,
                            kind=MeshNodeKind.DESKTOP_DAEMON,
                            platform=normalize_platform(entry.get("platform")),
                            status=status,
                            paired=paired,
                            revoked=revoked,
                            can_dispatch=paired and not revoked,
                            can_revoke=paired and not revoked,
                            action_authority=bool((effective_edge or has_desktop_control) and status is MeshNodeStatus.ONLINE),
                            capabilities=tuple(base_caps),
                            mcp_servers=tuple(effective_edge),
                            typed_capabilities=typed_caps,
                            last_seen_at=last_seen_iso,
                            degraded_state=str(entry.get("degraded_state") or "").strip() or None,
                            spool_count=_safe_int(entry.get("spool_count")),
                            spool_bytes=_safe_int(entry.get("spool_bytes")),
                            extension_id=item.extension_id,
                            reference=item.reference,
                            pairing_id=str(entry.get("pairing_id") or "").strip() or None,
                        )
                    )
            else:
                entry, _state = current_pairing(
                    state_payload,
                    extension_id=item.extension_id,
                    reference=item.reference,
                    name=item.name,
                )
                entry_owner = str(entry.get("owner_principal_id") or "").strip() if entry else ""
                owned_by_caller = bool(entry_owner) and entry_owner == owner_principal_id
                if entry and not owned_by_caller:
                    nodes.append(
                        MeshNodeSummary(
                            node_id=_safe_node_id(f"adapter:{item.extension_id}:{item.name}", f"adapter:{item.name}"),
                            label=item.name,
                            kind=MeshNodeKind.NODE_ADAPTER,
                            platform=MeshPlatform.UNKNOWN,
                            status=MeshNodeStatus.UNPAIRED,
                            paired=False,
                            revoked=False,
                            can_dispatch=False,
                            can_revoke=False,
                            action_authority=False,
                            capabilities=tuple(item.capabilities),
                            extension_id=item.extension_id,
                            reference=item.reference,
                        )
                    )
                    continue
                revoked = bool(item.revoked) or str((entry or {}).get("pairing_state") or "") == "revoked"
                paired = bool(item.paired) and not revoked
                last_seen_raw = str(entry.get("last_seen_at") or "").strip() or None if entry else None
                status = _status_from_last_seen(
                    paired=paired,
                    revoked=revoked,
                    last_seen_raw=last_seen_raw,
                    now=current_now,
                )
                nodes.append(
                    MeshNodeSummary(
                        node_id=_safe_node_id(
                            str((entry or {}).get("device_id") or f"adapter:{item.extension_id}:{item.name}"),
                            f"adapter:{item.name}",
                        ),
                        label=_sanitize_display_name((entry or {}).get("label") or item.name, item.name),
                        kind=MeshNodeKind.NODE_ADAPTER,
                        platform=normalize_platform((entry or {}).get("platform")),
                        status=status,
                        paired=paired,
                        revoked=revoked,
                        can_dispatch=False,
                        can_revoke=False,
                        action_authority=False,
                        capabilities=tuple(item.capabilities),
                        last_seen_at=_iso_utc(parse_timestamp(last_seen_raw)),
                        extension_id=item.extension_id,
                        reference=item.reference,
                        pairing_id=str((entry or {}).get("pairing_id") or "").strip() or None,
                    )
                )

    phone_pairings: list[dict] = []
    if owner is not None:
        phone_pairings = list_coach_phone_pairings(owner)
    elif owner_principal_id:
        phone_pairings = list_coach_phone_pairings_for_principal(owner_principal_id)

    for phone in phone_pairings:
        if not isinstance(phone, dict):
            continue
        pairing_id = str(phone.get("pairing_id") or "").strip()
        if not pairing_id:
            continue
        revoked = bool(phone.get("revoked"))
        last_seen_raw = str(phone.get("last_seen_at") or "").strip() or None
        status = _status_from_last_seen(
            paired=not revoked,
            revoked=revoked,
            last_seen_raw=last_seen_raw,
            now=current_now,
        )
        node_id = _safe_node_id(f"phone:{pairing_id}", f"phone:{pairing_id[:16]}")
        last_seen_iso = _iso_utc(parse_timestamp(last_seen_raw))
        phone_cap_state = (
            NodeCapabilityState.READY
            if (not revoked and status is MeshNodeStatus.ONLINE)
            else NodeCapabilityState.OFFLINE
        )
        phone_caps = (
            NodeCapability(
                id="voice:coach",
                kind=NodeCapabilityKind.VOICE,
                target_node_id=node_id,
                display_name="Voice Chat",
                state=phone_cap_state,
                risk_tier=NodeCapabilityRiskTier.LOW_RISK_LOCAL,
                tools=(),
                checked_at=last_seen_iso,
            ),
            NodeCapability(
                id="approval:one_tap",
                kind=NodeCapabilityKind.CONNECTOR,
                target_node_id=node_id,
                display_name="1-Tap Approvals",
                state=phone_cap_state,
                risk_tier=NodeCapabilityRiskTier.APPROVAL_REQUIRED,
                tools=(),
                checked_at=last_seen_iso,
            ),
            NodeCapability(
                id="handoff:2fa",
                kind=NodeCapabilityKind.CONNECTOR,
                target_node_id=node_id,
                display_name="2FA / CAPTCHA Handoff",
                state=phone_cap_state,
                risk_tier=NodeCapabilityRiskTier.APPROVAL_REQUIRED,
                tools=(),
                checked_at=last_seen_iso,
            ),
        )
        nodes.append(
            MeshNodeSummary(
                node_id=node_id,
                label=_sanitize_display_name(phone.get("label"), "iPhone"),
                kind=MeshNodeKind.COACH_PHONE,
                platform=MeshPlatform.IOS,
                status=status,
                paired=not revoked,
                revoked=revoked,
                can_dispatch=False,
                can_revoke=not revoked,
                action_authority=False,
                capabilities=("coach.use", "voice.chat", "approval.one_tap", "handoff.2fa"),
                typed_capabilities=phone_caps,
                last_seen_at=last_seen_iso,
                pairing_id=pairing_id,
            )
        )

    online_count = sum(1 for node in nodes if node.status is MeshNodeStatus.ONLINE)
    return DeviceMeshSnapshot(
        generated_at=now_iso or "",
        nodes=tuple(nodes),
        online_count=online_count,
        total_count=len(nodes),
    )


def format_node_mesh_prompt_summary(snapshot: DeviceMeshSnapshot) -> str:
    """Format a compact (~150-300 token), deterministic summary for the agent dynamic tail."""
    ordered_nodes = sorted(
        snapshot.nodes,
        key=lambda n: (0 if n.kind is MeshNodeKind.CORE_HOST else 1, n.node_id),
    )
    lines: list[str] = []
    for node in ordered_nodes:
        if node.revoked:
            continue
        safe_label = _sanitize_prompt_field(node.label, node.node_id)
        cap_parts: list[str] = []
        for cap in sorted(node.typed_capabilities, key=lambda c: c.id):
            if cap.state is NodeCapabilityState.DISABLED:
                continue
            safe_cap_id = _sanitize_prompt_field(cap.id, cap.id)
            if cap.state is NodeCapabilityState.NEEDS_AUTH and cap.auth_hint:
                safe_hint = _sanitize_prompt_field(cap.auth_hint, "auth required")
                cap_parts.append(f"{safe_cap_id} [needs_auth: {safe_hint}]")
            else:
                cap_parts.append(f"{safe_cap_id} [{cap.state.value}]")
        cap_summary = "; ".join(cap_parts[:8]) if cap_parts else "none"
        lines.append(
            f"- {safe_label} (id={node.node_id}, kind={node.kind.value}, "
            f"platform={node.platform.value}, status={node.status.value}): {cap_summary}"
        )
    if not lines:
        return ""
    lines.append("Use `device_mesh_list` to inspect live node status and full capabilities.")
    text = "\n".join(lines)
    if len(text) > MAX_PROMPT_MESH_CHARS:
        return text[: MAX_PROMPT_MESH_CHARS - 3].rstrip() + "..."
    return text


def build_prompt_node_mesh_context(
    owner_principal_id: str | None = None,
    *,
    owner: AuthenticatedOperator | None = None,
    now: datetime | None = None,
) -> str:
    """Build a bounded, owner-scoped node mesh summary for system prompt injection."""
    clean_principal = owner_principal_id.strip() if isinstance(owner_principal_id, str) and owner_principal_id.strip() else None
    if clean_principal is not None and owner is not None:
        owner_pid = str(owner.principal.principal_id or "").strip()
        if owner_pid != clean_principal:
            raise ValueError("prompt_mesh_owner_mismatch")
    resolved_principal = clean_principal
    if not resolved_principal and owner is not None:
        resolved_principal = owner.principal.principal_id
    snapshot = _build_device_mesh_for_principal(
        owner_principal_id=resolved_principal,
        owner=owner,
        now=now,
    )
    return format_node_mesh_prompt_summary(snapshot)


def _find_tool_on_node(
    node: MeshNodeSummary,
    tool_name: str,
    *,
    explicit_server: str | None = None,
) -> tuple[str, Any]:
    """Resolve ``tool_name`` strictly to an enabled MCP server hosted on ``node``."""
    expected_location = "core" if node.kind is MeshNodeKind.CORE_HOST else "edge"
    candidate_servers = (
        (explicit_server,)
        if explicit_server is not None and explicit_server in node.mcp_servers
        else (() if explicit_server is not None else node.mcp_servers)
    )
    for server_name in candidate_servers:
        cfg = mcp_manager.server_config(server_name) or {}
        if not cfg.get("enabled", True):
            continue
        if mcp_manager.server_location(server_name) != expected_location:
            continue
        for candidate in mcp_manager.get_server_tools(server_name):
            if str(getattr(candidate, "name", "")) == tool_name:
                return server_name, candidate
    raise MeshError("node_dispatch_tool_not_on_node", status_code=403)


def validate_edge_server_pinning(
    target: MeshNodeSummary,
    snapshot: DeviceMeshSnapshot,
    server_name: str,
) -> None:
    """Fail closed if an edge server's ``target_node_id`` mismatches or is ambiguous across online nodes."""
    pinned = mcp_manager.server_target_node_id(server_name)
    if pinned is not None and pinned != target.node_id:
        raise MeshError("node_target_mismatch", status_code=403)
    if pinned is None and target.kind is MeshNodeKind.DESKTOP_DAEMON:
        matching_online = [
            node
            for node in snapshot.nodes
            if node.kind is MeshNodeKind.DESKTOP_DAEMON
            and node.paired
            and not node.revoked
            and node.status is MeshNodeStatus.ONLINE
            and server_name in node.mcp_servers
        ]
        if len(matching_online) > 1:
            raise MeshError("node_target_ambiguous", status_code=409)


def _resolve_edge_server_for_tool(
    target: MeshNodeSummary,
    tool_name: str,
    *,
    explicit_server: str | None = None,
) -> str:
    """Resolve which enabled ``location: edge`` server on ``target`` owns ``tool_name``."""
    if explicit_server is not None:
        clean_server = explicit_server.strip()
        if not _SERVER_NAME_RE.fullmatch(clean_server):
            raise MeshError("node_dispatch_server_invalid", status_code=400)
        pinned = mcp_manager.server_target_node_id(clean_server)
        if pinned is not None and pinned != target.node_id:
            raise MeshError("node_target_mismatch", status_code=403)
        if clean_server not in target.mcp_servers:
            raise MeshError("node_dispatch_tool_not_on_node", status_code=403)
        cfg = mcp_manager.server_config(clean_server) or {}
        if not cfg.get("enabled", True) or mcp_manager.server_location(clean_server) != "edge":
            raise MeshError("node_dispatch_tool_not_on_node", status_code=403)
        return clean_server

    for cap in target.typed_capabilities:
        if (
            cap.kind is NodeCapabilityKind.MCP_SERVER
            and cap.display_name in target.mcp_servers
            and tool_name in cap.tools
        ):
            return cap.display_name

    for server_name in target.mcp_servers:
        cfg = mcp_manager.server_config(server_name) or {}
        if not cfg.get("enabled", True) or mcp_manager.server_location(server_name) != "edge":
            continue
        for candidate in mcp_manager.get_server_tools(server_name):
            if str(getattr(candidate, "name", "")) == tool_name:
                return server_name
    raise MeshError("node_dispatch_tool_not_on_node", status_code=403)


def _has_sensitive_arg(value: Any, key_hint: str | None = None) -> bool:
    if key_hint and looks_secret_bearing(key_hint):
        return True
    if isinstance(value, Mapping):
        return any(_has_sensitive_arg(v, str(k)) for k, v in value.items())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(_has_sensitive_arg(item, key_hint) for item in value)
    if isinstance(value, str) and _INLINE_SECRET_RE.search(value):
        return True
    return False


def _redact_output_value(value: Any, key_hint: str | None = None) -> Any:
    if key_hint and _is_sensitive_key(key_hint):
        return "[redacted]"
    if isinstance(value, Mapping):
        return {str(k): _redact_output_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_redact_output_value(item, key_hint) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return f"[binary:{len(value)} bytes]"
    if isinstance(value, str):
        return _INLINE_SECRET_RE.sub("[redacted]", value)
    return value


def _bound_output(raw: Any) -> str:
    candidate: Any = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, (Mapping, list)):
                candidate = parsed
    redacted = _redact_output_value(candidate)
    text = redacted if isinstance(redacted, str) else json.dumps(redacted, ensure_ascii=False, default=str)
    if len(text) > MAX_DISPATCH_OUTPUT_CHARS:
        return text[:MAX_DISPATCH_OUTPUT_CHARS] + "...[truncated]"
    return text


async def _invoke_tool_with_timeout(
    node_id: str,
    server_name: str,
    clean_tool: str,
    tool_obj: Any,
    args: dict[str, Any],
    mcp_caller: Callable[[str, str, dict[str, Any]], Awaitable[Any]] | None,
) -> Any:
    if mcp_caller is not None:
        return await asyncio.wait_for(
            mcp_caller(server_name, clean_tool, args),
            timeout=DISPATCH_TIMEOUT_SECONDS,
        )
    if hasattr(tool_obj, "forward") and callable(tool_obj.forward):
        fn = tool_obj.forward
        if asyncio.iscoroutinefunction(fn):
            return await asyncio.wait_for(fn(**args), timeout=DISPATCH_TIMEOUT_SECONDS)
        result = await asyncio.wait_for(
            run_in_tracked_thread(lambda: fn(**args), name=f"mesh-dispatch:{node_id}"),
            timeout=DISPATCH_TIMEOUT_SECONDS,
        )
        return await asyncio.wait_for(result, timeout=DISPATCH_TIMEOUT_SECONDS) if asyncio.iscoroutine(result) else result
    if callable(tool_obj):
        if asyncio.iscoroutinefunction(tool_obj):
            return await asyncio.wait_for(tool_obj(**args), timeout=DISPATCH_TIMEOUT_SECONDS)
        result = await asyncio.wait_for(
            run_in_tracked_thread(lambda: tool_obj(**args), name=f"mesh-dispatch:{node_id}"),
            timeout=DISPATCH_TIMEOUT_SECONDS,
        )
        return await asyncio.wait_for(result, timeout=DISPATCH_TIMEOUT_SECONDS) if asyncio.iscoroutine(result) else result
    raise MeshError("node_dispatch_unavailable", status_code=503)


async def dispatch_to_mesh_node(
    owner: AuthenticatedOperator,
    node_id: str,
    *,
    action: MeshDispatchAction,
    tool_name: str | None = None,
    server_name: str | None = None,
    arguments: dict[str, Any] | None = None,
    confirmed: bool = False,
    now: datetime | None = None,
    mcp_caller: Callable[[str, str, dict[str, Any]], Awaitable[Any]] | None = None,
    rpc_caller: Callable[[MeshNodeSummary, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    idempotency_key: str | None = None,
    allow_approval_bypass: bool = False,
) -> MeshDispatchResult:
    """Safely dispatch a status check or policy-gated MCP tool call to one node."""
    current_now = _utc_now(now)
    snapshot = build_device_mesh(owner, now=current_now)
    target = next((n for n in snapshot.nodes if n.node_id == node_id), None)
    if target is None:
        raise MeshError("node_not_found", status_code=404)
    if target.revoked or not target.paired:
        raise MeshError("node_not_paired", status_code=409)
    if not target.can_dispatch:
        raise MeshError("node_dispatch_forbidden", status_code=403)

    if action in (MeshDispatchAction.PING, MeshDispatchAction.CAPABILITIES):
        is_online = target.status is MeshNodeStatus.ONLINE
        outcome = MeshDispatchStatus.COMPLETED if is_online else MeshDispatchStatus.UNAVAILABLE
        reason = None if is_online else "node_not_online"
        await log_integration_event(
            integration_type="node_mesh",
            name=target.node_id,
            outcome=outcome.value,
            details={
                "node_id": target.node_id,
                "action": action.value,
                "status": target.status.value,
            },
            session_id=owner.session_id,
            actor=owner.principal.principal_id,
            policy_mode=get_current_mcp_policy_mode(),
        )
        return MeshDispatchResult(
            node_id=target.node_id,
            action=action,
            status=outcome,
            checked_at=_iso_utc(current_now) or "",
            node_status=target.status,
            capabilities=target.capabilities,
            mcp_servers=target.mcp_servers,
            reason_code=reason,
        )

    # Targeted action dispatch: require explicit confirmation before running actions.
    if confirmed is not True:
        raise MeshError("node_dispatch_confirmation_required", status_code=403)

    if action is MeshDispatchAction.DESKTOP_RPC:
        # All desktop accessibility reads/actions must pass through DesktopControlService
        # (/api/desktop-control/*) so grants, approval tokens, kill-switch, and ledger apply.
        raise MeshError("node_desktop_rpc_use_desktop_control_api", status_code=403)

    # Targeted MCP tool call: fail closed on every policy/approval/seam/location gate.
    if not isinstance(tool_name, str) or not _TOOL_NAME_RE.fullmatch(tool_name.strip()):
        raise MeshError("node_dispatch_tool_required", status_code=400)
    clean_tool = tool_name.strip()
    if arguments is None:
        args: dict[str, Any] = {}
    elif isinstance(arguments, dict):
        args = arguments
    else:
        raise MeshError("node_dispatch_args_invalid", status_code=400)
    try:
        encoded_args = json.dumps(args, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise MeshError("node_dispatch_args_invalid", status_code=400) from exc
    if len(encoded_args.encode("utf-8")) > MAX_DISPATCH_ARGS_BYTES:
        raise MeshError("node_dispatch_payload_too_large", status_code=413)
    if withheld_paths(args) or _has_sensitive_arg(args):
        raise MeshError("node_dispatch_sensitive_args_forbidden", status_code=403)

    if not agent_tools_available():
        raise MeshError("mcp_adapter_seam_closed", status_code=503)

    policy_mode = get_current_mcp_policy_mode()
    if policy_mode == "disabled":
        raise MeshError("mcp_policy_disabled", status_code=403)
    if policy_mode == "approval" and not allow_approval_bypass:
        raise MeshError("node_dispatch_approval_required", status_code=403)

    if target.status is not MeshNodeStatus.ONLINE:
        raise MeshError("node_offline", status_code=409)

    if target.kind is MeshNodeKind.DESKTOP_DAEMON:
        resolved_server = _resolve_edge_server_for_tool(
            target,
            clean_tool,
            explicit_server=server_name,
        )
        validate_edge_server_pinning(target, snapshot, resolved_server)
        if not allow_approval_bypass and mcp_manager.tool_always_asks(resolved_server, clean_tool):
            raise MeshError("node_dispatch_approval_required", status_code=403)

        from src.nodes.desktop_rpc_relay import (
            NodeRpcMethod,
            bind_desktop_rpc_owner,
            desktop_rpc_relay,
        )

        relay_params: dict[str, Any] = {
            "server": resolved_server,
            "tool": clean_tool,
            "arguments": args,
        }
        if idempotency_key and idempotency_key.strip():
            relay_params["idempotency_key"] = idempotency_key.strip()

        active_rpc_caller = rpc_caller or desktop_rpc_relay.call
        try:
            with bind_desktop_rpc_owner(owner.principal.principal_id):
                raw_envelope = await asyncio.wait_for(
                    active_rpc_caller(target, NodeRpcMethod.EDGE_MCP_CALL_TOOL.value, relay_params),
                    timeout=DISPATCH_TIMEOUT_SECONDS + 2.0,
                )
        except TimeoutError as exc:
            await log_integration_event(
                integration_type="node_mesh",
                name=f"{target.node_id}/{resolved_server}",
                outcome=MeshDispatchStatus.UNAVAILABLE.value,
                details={
                    "node_id": target.node_id,
                    "server_name": resolved_server,
                    "tool_name": clean_tool,
                    "status": "timeout",
                },
                session_id=owner.session_id,
                actor=owner.principal.principal_id,
                policy_mode=policy_mode,
            )
            raise MeshError("node_dispatch_timeout", status_code=504) from exc
        except MeshError:
            raise
        except Exception as exc:
            await log_integration_event(
                integration_type="node_mesh",
                name=f"{target.node_id}/{resolved_server}",
                outcome=MeshDispatchStatus.UNAVAILABLE.value,
                details={
                    "node_id": target.node_id,
                    "server_name": resolved_server,
                    "tool_name": clean_tool,
                    "status": MeshDispatchStatus.UNAVAILABLE.value,
                },
                session_id=owner.session_id,
                actor=owner.principal.principal_id,
                policy_mode=policy_mode,
            )
            raise MeshError("node_dispatch_failed", status_code=502) from exc

        if not isinstance(raw_envelope, dict):
            raise MeshError("node_dispatch_failed", status_code=502)
        if raw_envelope.get("status") == "error":
            await log_integration_event(
                integration_type="node_mesh",
                name=f"{target.node_id}/{resolved_server}",
                outcome=MeshDispatchStatus.UNAVAILABLE.value,
                details={
                    "node_id": target.node_id,
                    "server_name": resolved_server,
                    "tool_name": clean_tool,
                    "status": "error",
                    "error_code": str(raw_envelope.get("code") or "edge_mcp_error")[:64],
                },
                session_id=owner.session_id,
                actor=owner.principal.principal_id,
                policy_mode=policy_mode,
            )
            raise MeshError("node_dispatch_failed", status_code=502)
        raw_output: Any = raw_envelope.get("result")
    else:
        resolved_server, tool_obj = _find_tool_on_node(
            target,
            clean_tool,
            explicit_server=server_name,
        )
        if not allow_approval_bypass and mcp_manager.tool_always_asks(resolved_server, clean_tool):
            raise MeshError("node_dispatch_approval_required", status_code=403)

        try:
            raw_output = await _invoke_tool_with_timeout(
                target.node_id,
                resolved_server,
                clean_tool,
                tool_obj,
                args,
                mcp_caller,
            )
        except TimeoutError as exc:
            await log_integration_event(
                integration_type="node_mesh",
                name=f"{target.node_id}/{resolved_server}",
                outcome=MeshDispatchStatus.UNAVAILABLE.value,
                details={
                    "node_id": target.node_id,
                    "server_name": resolved_server,
                    "tool_name": clean_tool,
                    "status": "timeout",
                },
                session_id=owner.session_id,
                actor=owner.principal.principal_id,
                policy_mode=policy_mode,
            )
            raise MeshError("node_dispatch_timeout", status_code=504) from exc
        except MeshError:
            raise
        except Exception as exc:
            await log_integration_event(
                integration_type="node_mesh",
                name=f"{target.node_id}/{resolved_server}",
                outcome=MeshDispatchStatus.UNAVAILABLE.value,
                details={
                    "node_id": target.node_id,
                    "server_name": resolved_server,
                    "tool_name": clean_tool,
                    "status": MeshDispatchStatus.UNAVAILABLE.value,
                },
                session_id=owner.session_id,
                actor=owner.principal.principal_id,
                policy_mode=policy_mode,
            )
            raise MeshError("node_dispatch_failed", status_code=502) from exc

    bounded = _bound_output(raw_output)
    await log_integration_event(
        integration_type="node_mesh",
        name=f"{target.node_id}/{resolved_server}",
        outcome=MeshDispatchStatus.COMPLETED.value,
        details={
            "node_id": target.node_id,
            "server_name": resolved_server,
            "tool_name": clean_tool,
            "status": MeshDispatchStatus.COMPLETED.value,
        },
        session_id=owner.session_id,
        actor=owner.principal.principal_id,
        policy_mode=policy_mode,
    )
    return MeshDispatchResult(
        node_id=target.node_id,
        action=action,
        status=MeshDispatchStatus.COMPLETED,
        checked_at=_iso_utc(current_now) or "",
        node_status=target.status,
        tool_name=clean_tool,
        server_name=resolved_server,
        output=bounded,
        capabilities=target.capabilities,
        mcp_servers=target.mcp_servers,
    )


def _persist_sanitized_probe_state(
    *,
    owner_principal_id: str,
    target: MeshNodeSummary,
    probed_servers: list[str],
    probed_caps: list[dict[str, Any]],
    probed_at: str,
) -> tuple[bool, str | None]:
    """Persist sanitized probe telemetry back to pairing state using optimistic CAS.

    Never grants or modifies ``desktop_control_enabled``, ``action_authority``,
    or unconfigured MCP server authority.
    """
    if not target.extension_id or not target.reference:
        return False, "pairing_locator_missing"
    state_payload = load_extension_state_payload()
    expected_revision = int(state_payload.get("revision") or 0)
    adapter_name = "openclaw-device"
    for item in _load_node_inventory(state_payload):
        if item.extension_id == target.extension_id and item.reference == target.reference:
            adapter_name = item.name
            break
    entry, pairing_state = current_pairing(
        state_payload,
        extension_id=target.extension_id,
        reference=target.reference,
        name=adapter_name,
        device_id=target.node_id,
        pairing_id=target.pairing_id,
    )
    if not entry:
        return False, "pairing_not_found"
    if str(entry.get("owner_principal_id") or "").strip() != owner_principal_id:
        return False, "pairing_owner_mismatch"
    if bool(entry.get("revoked")) or pairing_state.lifecycle is PairingLifecycleState.REVOKED:
        return False, "pairing_revoked"
    if pairing_state.lifecycle is not PairingLifecycleState.PAIRED:
        return False, "pairing_not_active"

    # Copy existing entry strictly; update only sanitized probe telemetry fields.
    updated_entry = dict(entry)
    updated_entry["advertised_mcp_servers"] = list(probed_servers)
    updated_entry["advertised_capabilities"] = list(probed_caps)
    updated_entry["last_probed_at"] = probed_at
    updated_entry["action_authority"] = False
    # Never copy desktop_control_enabled from probe telemetry.
    if (
        target.extension_id == DEFAULT_NODE_EXTENSION_ID
        and target.reference == DEFAULT_NODE_REFERENCE
    ):
        set_node_adapter_device_pairing_entry(
            state_payload,
            extension_id=target.extension_id,
            reference=target.reference,
            name=adapter_name,
            device_id=target.node_id,
            pairing=updated_entry,
        )
    else:
        set_node_adapter_pairing_entry(
            state_payload,
            extension_id=target.extension_id,
            reference=target.reference,
            name=adapter_name,
            pairing=updated_entry,
        )
    try:
        save_extension_state_payload(state_payload, expected_revision=expected_revision)
    except ExtensionStateRevisionConflict:
        return False, "revision_conflict"
    except ExtensionStateBusy:
        return False, "extension_state_busy"
    return True, None


async def probe_mesh_node(
    owner: AuthenticatedOperator,
    node_id: str,
    *,
    now: datetime | None = None,
    rpc_caller: Callable[[MeshNodeSummary, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Explicit operator-triggered capability probe for one node (zero startup probing)."""
    current_now = _utc_now(now)
    probed_at = _iso_utc(current_now) or ""
    snapshot = build_device_mesh(owner, now=current_now)
    target = next((n for n in snapshot.nodes if n.node_id == node_id), None)
    if target is None:
        raise MeshError("node_not_found", status_code=404)

    if target.kind is MeshNodeKind.CORE_HOST:
        return {
            "node_id": target.node_id,
            "label": target.label,
            "kind": target.kind.value,
            "status": target.status.value,
            "probed_at": probed_at,
            "bridge_reachable": None,
            "edge_mcp_servers": [],
            "mcp_servers": list(target.mcp_servers),
            "capabilities": list(target.capabilities),
            "typed_capabilities": [cap.to_dict() for cap in target.typed_capabilities],
            "in_doubt_calls": [],
        }

    if target.kind is not MeshNodeKind.DESKTOP_DAEMON:
        return {
            "node_id": target.node_id,
            "label": target.label,
            "kind": target.kind.value,
            "status": target.status.value,
            "probed_at": probed_at,
            "bridge_reachable": None,
            "edge_mcp_servers": [],
            "mcp_servers": list(target.mcp_servers),
            "capabilities": list(target.capabilities),
            "typed_capabilities": [cap.to_dict() for cap in target.typed_capabilities],
            "in_doubt_calls": [],
        }

    if target.revoked or not target.paired:
        raise MeshError("node_not_paired", status_code=409)
    if target.status is not MeshNodeStatus.ONLINE:
        raise MeshError("node_offline", status_code=409)

    from src.nodes.desktop_rpc_relay import (
        NodeRpcMethod,
        bind_desktop_rpc_owner,
        desktop_rpc_relay,
        list_in_doubt_node_rpc_calls,
    )

    active_rpc_caller = rpc_caller or desktop_rpc_relay.call
    try:
        with bind_desktop_rpc_owner(owner.principal.principal_id):
            raw = await asyncio.wait_for(
                active_rpc_caller(target, NodeRpcMethod.EDGE_PROBE_CAPABILITIES.value, {}),
                timeout=DISPATCH_TIMEOUT_SECONDS + 2.0,
            )
    except TimeoutError as exc:
        raise MeshError("node_dispatch_timeout", status_code=504) from exc
    except MeshError:
        raise
    except Exception as exc:
        raise MeshError("node_dispatch_failed", status_code=502) from exc

    if not isinstance(raw, dict) or raw.get("status") != "ok" or not isinstance(raw.get("result"), dict):
        raise MeshError("node_probe_failed", status_code=502)

    result_body = raw["result"]
    probed_servers = sanitize_edge_mcp_servers(result_body.get("edge_mcp_servers"))
    probed_caps = sanitize_advertised_capabilities(result_body.get("advertised_capabilities"))
    bridge_reachable = (
        bool(result_body["bridge_reachable"])
        if isinstance(result_body.get("bridge_reachable"), bool)
        else False
    )
    in_doubt_calls = await asyncio.to_thread(
        list_in_doubt_node_rpc_calls,
        owner_principal_id=owner.principal.principal_id,
        node_id=target.node_id,
    )
    probe_persisted, probe_persist_reason = await asyncio.to_thread(
        _persist_sanitized_probe_state,
        owner_principal_id=owner.principal.principal_id,
        target=target,
        probed_servers=probed_servers,
        probed_caps=probed_caps,
        probed_at=probed_at,
    )
    if probe_persisted:
        refreshed_snapshot = build_device_mesh(owner, now=current_now)
        refreshed_target = next((n for n in refreshed_snapshot.nodes if n.node_id == target.node_id), None)
        if refreshed_target is not None:
            target = refreshed_target
    await log_integration_event(
        integration_type="node_mesh",
        name=f"{target.node_id}/probe",
        outcome=MeshDispatchStatus.COMPLETED.value,
        details={
            "node_id": target.node_id,
            "bridge_reachable": bridge_reachable,
            "edge_mcp_server_count": len(probed_servers),
            "in_doubt_count": len(in_doubt_calls),
            "probe_persisted": probe_persisted,
        },
        session_id=owner.session_id,
        actor=owner.principal.principal_id,
        policy_mode=get_current_mcp_policy_mode(),
    )
    result_payload: dict[str, Any] = {
        "node_id": target.node_id,
        "label": target.label,
        "kind": target.kind.value,
        "status": target.status.value,
        "probed_at": probed_at,
        "bridge_reachable": bridge_reachable,
        "edge_mcp_servers": probed_servers,
        "advertised_capabilities": probed_caps,
        "mcp_servers": list(target.mcp_servers),
        "capabilities": list(target.capabilities),
        "typed_capabilities": [cap.to_dict() for cap in target.typed_capabilities],
        "in_doubt_calls": in_doubt_calls,
        "probe_persisted": probe_persisted,
    }
    if probe_persist_reason is not None:
        result_payload["probe_persist_reason"] = probe_persist_reason
    return result_payload


async def dispatch_desktop_rpc_to_node(
    owner: AuthenticatedOperator,
    node_id: str,
    *,
    method: str,
    params: dict[str, Any],
    now: datetime | None = None,
    rpc_caller: Callable[[MeshNodeSummary, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Dispatch a typed desktop accessibility RPC frame to an opted-in online desktop daemon node.

    Unlike generic ``MCP_TOOL`` dispatch, this dedicated seam validates the node's explicit
    ``desktop_control`` capability directly (never routing through ``mcp_manager``) and never
    logs raw typed text or approval tokens in audit details.
    """
    current_now = _utc_now(now)
    if method not in _ALLOWED_DESKTOP_RPC_METHODS:
        raise MeshError("node_desktop_rpc_method_forbidden", status_code=403)
    if not isinstance(params, dict):
        raise MeshError("node_desktop_rpc_params_invalid", status_code=400)
    try:
        encoded = json.dumps(params, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise MeshError("node_desktop_rpc_params_invalid", status_code=400) from exc
    if len(encoded.encode("utf-8")) > MAX_DISPATCH_ARGS_BYTES:
        raise MeshError("node_dispatch_payload_too_large", status_code=413)

    snapshot = build_device_mesh(owner, now=current_now)
    target = next((n for n in snapshot.nodes if n.node_id == node_id), None)
    if target is None:
        raise MeshError("node_not_found", status_code=404)
    if target.kind is not MeshNodeKind.DESKTOP_DAEMON:
        raise MeshError("node_desktop_rpc_wrong_kind", status_code=403)
    if target.revoked or not target.paired:
        raise MeshError("node_not_paired", status_code=409)
    if not target.can_dispatch or "desktop_control" not in target.capabilities:
        raise MeshError("node_desktop_control_not_enabled", status_code=403)
    if target.status is not MeshNodeStatus.ONLINE:
        raise MeshError("node_offline", status_code=409)

    if rpc_caller is None:
        raise MeshError("node_desktop_rpc_unavailable", status_code=503)

    audit_details = {
        "node_id": target.node_id,
        "action": MeshDispatchAction.DESKTOP_RPC.value,
        "method": method,
        "app_id": str(params.get("app_id") or "")[:128],
        "action_kind": str(params.get("action_kind") or "")[:32],
        "idempotency_key": str(params.get("idempotency_key") or "")[:128],
    }
    from src.nodes.desktop_rpc_relay import bind_desktop_rpc_owner

    try:
        with bind_desktop_rpc_owner(owner.principal.principal_id):
            raw = await asyncio.wait_for(
                rpc_caller(target, method, params),
                timeout=DISPATCH_TIMEOUT_SECONDS,
            )
    except TimeoutError as exc:
        await log_integration_event(
            integration_type="node_mesh",
            name=f"{target.node_id}/desktop_rpc",
            outcome=MeshDispatchStatus.UNAVAILABLE.value,
            details={**audit_details, "status": "timeout"},
            session_id=owner.session_id,
            actor=owner.principal.principal_id,
            policy_mode=get_current_mcp_policy_mode(),
        )
        raise MeshError("node_dispatch_timeout", status_code=504) from exc
    except MeshError as exc:
        if exc.code == "node_dispatch_timeout":
            await log_integration_event(
                integration_type="node_mesh",
                name=f"{target.node_id}/desktop_rpc",
                outcome=MeshDispatchStatus.UNAVAILABLE.value,
                details={**audit_details, "status": "timeout"},
                session_id=owner.session_id,
                actor=owner.principal.principal_id,
                policy_mode=get_current_mcp_policy_mode(),
            )
        raise
    except Exception as exc:
        await log_integration_event(
            integration_type="node_mesh",
            name=f"{target.node_id}/desktop_rpc",
            outcome=MeshDispatchStatus.UNAVAILABLE.value,
            details={**audit_details, "status": MeshDispatchStatus.UNAVAILABLE.value},
            session_id=owner.session_id,
            actor=owner.principal.principal_id,
            policy_mode=get_current_mcp_policy_mode(),
        )
        raise MeshError("node_dispatch_failed", status_code=502) from exc

    if not isinstance(raw, dict):
        raise MeshError("node_desktop_rpc_malformed_response", status_code=502)

    await log_integration_event(
        integration_type="node_mesh",
        name=f"{target.node_id}/desktop_rpc",
        outcome=MeshDispatchStatus.COMPLETED.value,
        details={**audit_details, "status": MeshDispatchStatus.COMPLETED.value},
        session_id=owner.session_id,
        actor=owner.principal.principal_id,
        policy_mode=get_current_mcp_policy_mode(),
    )
    return raw

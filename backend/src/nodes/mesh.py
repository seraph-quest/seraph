"""Owner-scoped multi-device mesh inventory and targeted node dispatch."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any

from config.settings import settings
from src.audit.formatting import _is_sensitive_key
from src.audit.runtime import log_integration_event
from src.auth.coach_phone import list_coach_phone_pairings
from src.auth.service import AuthenticatedOperator
from src.extensions.node_adapters import NodeAdapterInventoryEntry, list_node_adapter_inventory
from src.extensions.paired_edge import (
    DEFAULT_NODE_EXTENSION_ID,
    DEFAULT_NODE_REFERENCE,
    current_pairing,
    parse_timestamp,
)
from src.extensions.registry import ExtensionRegistry, default_manifest_roots_for_workspace
from src.extensions.state import connector_enabled_overrides, load_extension_state_payload
from src.runtime_plugins.external_adapters import agent_tools_available
from src.tools.mcp_manager import mcp_manager
from src.tools.policy import get_current_mcp_policy_mode
from src.tools.sensitive_arguments import looks_secret_bearing, withheld_paths
from src.utils.background import run_in_tracked_thread
from src.utils.clock import get_clock

CORE_HOST_NODE_ID = "core-host"
ONLINE_THRESHOLD = timedelta(minutes=5)
STALE_THRESHOLD = timedelta(minutes=30)
MAX_DISPATCH_ARGS_BYTES = 16 * 1024
MAX_DISPATCH_OUTPUT_CHARS = 8 * 1024
MAX_EDGE_MCP_SERVERS = 32
DISPATCH_TIMEOUT_SECONDS = 30.0

_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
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


def build_device_mesh(
    owner: AuthenticatedOperator,
    *,
    now: datetime | None = None,
) -> DeviceMeshSnapshot:
    """Build an owner-scoped snapshot of every device/node known to Seraph."""
    current_now = _utc_now(now)
    owner_principal_id = owner.principal.principal_id
    state_payload = load_extension_state_payload()
    core_servers, configured_edge_servers = _mcp_servers_by_location()
    configured_edge_set = set(configured_edge_servers)

    nodes: list[MeshNodeSummary] = [
        MeshNodeSummary(
            node_id=CORE_HOST_NODE_ID,
            label="Seraph Core Host",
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
            last_seen_at=_iso_utc(current_now),
        )
    ]

    for item in _load_node_inventory(state_payload):
        is_default_desktop = (
            item.extension_id == DEFAULT_NODE_EXTENSION_ID
            and item.reference == DEFAULT_NODE_REFERENCE
        )
        entry, _state = current_pairing(
            state_payload,
            extension_id=item.extension_id,
            reference=item.reference,
            name=item.name,
        )
        entry_owner = str(entry.get("owner_principal_id") or "").strip() if entry else ""
        owned_by_caller = bool(entry_owner) and entry_owner == owner_principal_id

        if is_default_desktop:
            if not owned_by_caller:
                continue
            revoked = bool(item.revoked) or str(entry.get("pairing_state") or "") == "revoked"
            paired = bool(item.paired) and not revoked
            last_seen_raw = str(entry.get("last_seen_at") or "").strip() or None
            status = _status_from_last_seen(
                paired=paired,
                revoked=revoked,
                last_seen_raw=last_seen_raw,
                now=current_now,
            )
            advertised = sanitize_edge_mcp_servers(entry.get("advertised_mcp_servers"))
            # Fail closed: only explicitly advertised servers intersected with
            # enabled host-configured edge servers are exposed on this node.
            effective_edge = sorted(set(advertised) & configured_edge_set) if paired else []
            base_caps = list(item.capabilities) or ["media.ingest"]
            raw_opt_in_caps = entry.get("advertised_capabilities")
            if paired and not revoked:
                if bool(entry.get("desktop_control_enabled")) and "desktop_control" not in base_caps:
                    base_caps.append("desktop_control")
                if isinstance(raw_opt_in_caps, (list, tuple)):
                    for cap in raw_opt_in_caps:
                        if isinstance(cap, str) and cap in _OPT_IN_DESKTOP_CAPABILITIES and cap not in base_caps:
                            base_caps.append(cap)
            has_desktop_control = paired and not revoked and "desktop_control" in base_caps
            node_id = _safe_node_id(
                str(entry.get("device_id") or ""),
                f"desktop:{item.name}",
            )
            nodes.append(
                MeshNodeSummary(
                    node_id=node_id,
                    label=str(entry.get("label") or item.name or "Desktop Daemon"),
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
                    last_seen_at=_iso_utc(parse_timestamp(last_seen_raw)),
                    degraded_state=str(entry.get("degraded_state") or "").strip() or None,
                    spool_count=_safe_int(entry.get("spool_count")),
                    spool_bytes=_safe_int(entry.get("spool_bytes")),
                    extension_id=item.extension_id,
                    reference=item.reference,
                    pairing_id=str(entry.get("pairing_id") or "").strip() or None,
                )
            )
        else:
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
                    label=str((entry or {}).get("label") or item.name),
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

    for phone in list_coach_phone_pairings(owner):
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
        nodes.append(
            MeshNodeSummary(
                node_id=_safe_node_id(f"phone:{pairing_id}", f"phone:{pairing_id[:16]}"),
                label=str(phone.get("label") or "iPhone"),
                kind=MeshNodeKind.COACH_PHONE,
                platform=MeshPlatform.IOS,
                status=status,
                paired=not revoked,
                revoked=revoked,
                can_dispatch=False,
                can_revoke=not revoked,
                action_authority=False,
                capabilities=("coach.use", "voice.chat"),
                last_seen_at=_iso_utc(parse_timestamp(last_seen_raw)),
                pairing_id=pairing_id,
            )
        )

    online_count = sum(1 for node in nodes if node.status is MeshNodeStatus.ONLINE)
    return DeviceMeshSnapshot(
        generated_at=_iso_utc(current_now) or "",
        nodes=tuple(nodes),
        online_count=online_count,
        total_count=len(nodes),
    )


def _find_tool_on_node(node: MeshNodeSummary, tool_name: str) -> tuple[str, Any]:
    """Resolve ``tool_name`` strictly to an enabled MCP server hosted on ``node``."""
    expected_location = "core" if node.kind is MeshNodeKind.CORE_HOST else "edge"
    for server_name in node.mcp_servers:
        cfg = mcp_manager.server_config(server_name) or {}
        if not cfg.get("enabled", True):
            continue
        if mcp_manager.server_location(server_name) != expected_location:
            continue
        for candidate in mcp_manager.get_server_tools(server_name):
            if str(getattr(candidate, "name", "")) == tool_name:
                return server_name, candidate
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
    arguments: dict[str, Any] | None = None,
    confirmed: bool = False,
    now: datetime | None = None,
    mcp_caller: Callable[[str, str, dict[str, Any]], Awaitable[Any]] | None = None,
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

    # Targeted action dispatch: require explicit confirmation for both DESKTOP_RPC and MCP_TOOL.
    if confirmed is not True:
        raise MeshError("node_dispatch_confirmation_required", status_code=403)

    if action is MeshDispatchAction.DESKTOP_RPC:
        from src.nodes.desktop_rpc_relay import desktop_rpc_relay

        method = tool_name.strip() if isinstance(tool_name, str) else ""
        params = {} if arguments is None else arguments
        raw_result = await dispatch_desktop_rpc_to_node(
            owner,
            node_id,
            method=method,
            params=params,
            now=current_now,
            rpc_caller=desktop_rpc_relay.call,
        )
        return MeshDispatchResult(
            node_id=target.node_id,
            action=action,
            status=MeshDispatchStatus.COMPLETED,
            checked_at=_iso_utc(current_now) or "",
            node_status=target.status,
            tool_name=method,
            output=_bound_output(raw_result),
            capabilities=target.capabilities,
            mcp_servers=target.mcp_servers,
        )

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
    if policy_mode == "approval":
        raise MeshError("node_dispatch_approval_required", status_code=403)

    if target.status is not MeshNodeStatus.ONLINE:
        raise MeshError("node_offline", status_code=409)

    server_name, tool_obj = _find_tool_on_node(target, clean_tool)
    if mcp_manager.tool_always_asks(server_name, clean_tool):
        raise MeshError("node_dispatch_approval_required", status_code=403)

    try:
        raw_output = await _invoke_tool_with_timeout(
            target.node_id,
            server_name,
            clean_tool,
            tool_obj,
            args,
            mcp_caller,
        )
    except TimeoutError as exc:
        await log_integration_event(
            integration_type="node_mesh",
            name=f"{target.node_id}/{server_name}",
            outcome=MeshDispatchStatus.UNAVAILABLE.value,
            details={
                "node_id": target.node_id,
                "server_name": server_name,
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
            name=f"{target.node_id}/{server_name}",
            outcome=MeshDispatchStatus.UNAVAILABLE.value,
            details={
                "node_id": target.node_id,
                "server_name": server_name,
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
        name=f"{target.node_id}/{server_name}",
        outcome=MeshDispatchStatus.COMPLETED.value,
        details={
            "node_id": target.node_id,
            "server_name": server_name,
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
        server_name=server_name,
        output=bounded,
        capabilities=target.capabilities,
        mcp_servers=target.mcp_servers,
    )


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

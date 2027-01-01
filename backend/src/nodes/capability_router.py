"""Owner-scoped, fail-closed cross-node capability router (#1836)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from src.auth.service import AuthenticatedOperator
from src.nodes.mesh import (
    DeviceMeshSnapshot,
    MeshNodeKind,
    MeshNodeStatus,
    MeshNodeSummary,
    NodeCapability,
    NodeCapabilityKind,
    NodeCapabilityRiskTier,
    NodeCapabilitySetupAction,
    NodeCapabilityState,
    build_device_mesh,
)
from src.tools.mcp_manager import mcp_manager
from src.tools.policy import get_current_mcp_policy_mode


class CapabilityRouteStatus(StrEnum):
    READY = "ready"
    OFFLINE = "offline"
    DEGRADED = "degraded"
    NEEDS_AUTH = "needs_auth"
    NEEDS_SETUP = "needs_setup"
    AMBIGUOUS = "ambiguous"
    APPROVAL_REQUIRED = "approval_required"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class CapabilityRouteRequest:
    capability_id: str | None = None
    kind: NodeCapabilityKind | None = None
    server_name: str | None = None
    tool_name: str | None = None
    preferred_node_id: str | None = None
    require_dispatchable: bool = True
    require_approval_check: bool = False


@dataclass(frozen=True)
class CapabilityRouteCandidate:
    node_id: str
    node_label: str
    node_kind: MeshNodeKind
    node_status: MeshNodeStatus
    can_dispatch: bool
    capability_id: str
    capability_kind: NodeCapabilityKind
    capability_state: NodeCapabilityState
    risk_tier: NodeCapabilityRiskTier
    auth_hint: str | None = None
    setup_action: NodeCapabilitySetupAction | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_label": self.node_label,
            "node_kind": self.node_kind.value,
            "node_status": self.node_status.value,
            "can_dispatch": self.can_dispatch,
            "capability_id": self.capability_id,
            "capability_kind": self.capability_kind.value,
            "capability_state": self.capability_state.value,
            "risk_tier": self.risk_tier.value,
            "auth_hint": self.auth_hint,
            "setup_action": self.setup_action.value if self.setup_action is not None else None,
        }


@dataclass(frozen=True)
class CapabilityRouteResult:
    status: CapabilityRouteStatus
    reason_code: str
    target_node_id: str | None = None
    target_node_label: str | None = None
    target_node_kind: MeshNodeKind | None = None
    capability_id: str | None = None
    capability_kind: NodeCapabilityKind | None = None
    capability_state: NodeCapabilityState | None = None
    server_name: str | None = None
    tool_name: str | None = None
    risk_tier: NodeCapabilityRiskTier | None = None
    requires_approval: bool = False
    auth_hint: str | None = None
    setup_action: NodeCapabilitySetupAction | None = None
    candidates: tuple[CapabilityRouteCandidate, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "reason_code": self.reason_code,
            "target_node_id": self.target_node_id,
            "target_node_label": self.target_node_label,
            "target_node_kind": self.target_node_kind.value if self.target_node_kind is not None else None,
            "capability_id": self.capability_id,
            "capability_kind": self.capability_kind.value if self.capability_kind is not None else None,
            "capability_state": self.capability_state.value if self.capability_state is not None else None,
            "server_name": self.server_name,
            "tool_name": self.tool_name,
            "risk_tier": self.risk_tier.value if self.risk_tier is not None else None,
            "requires_approval": self.requires_approval,
            "auth_hint": self.auth_hint,
            "setup_action": self.setup_action.value if self.setup_action is not None else None,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


def _to_candidate(node: MeshNodeSummary, cap: NodeCapability) -> CapabilityRouteCandidate:
    return CapabilityRouteCandidate(
        node_id=node.node_id,
        node_label=node.label,
        node_kind=node.kind,
        node_status=node.status,
        can_dispatch=node.can_dispatch,
        capability_id=cap.id,
        capability_kind=cap.kind,
        capability_state=cap.state,
        risk_tier=cap.risk_tier,
        auth_hint=cap.auth_hint,
        setup_action=cap.setup_action,
    )


def _capability_matches(
    cap: NodeCapability,
    *,
    capability_id: str | None,
    kind: NodeCapabilityKind | None,
    server_name: str | None,
    tool_name: str | None,
) -> bool:
    if capability_id is not None and cap.id != capability_id:
        return False
    if kind is not None and cap.kind is not kind:
        return False
    if server_name is not None:
        if cap.kind is not NodeCapabilityKind.MCP_SERVER or cap.display_name != server_name:
            return False
    if tool_name is not None:
        if tool_name in cap.tools:
            return True
        if cap.kind is NodeCapabilityKind.MCP_SERVER:
            try:
                server_tools = mcp_manager.get_server_tools(cap.display_name)
            except Exception:
                server_tools = []
            if any(str(getattr(candidate, "name", "") or "") == tool_name for candidate in server_tools):
                return True
        return False
    return True


def _classify_non_ready(
    node: MeshNodeSummary,
    cap: NodeCapability,
    *,
    require_dispatchable: bool,
) -> tuple[CapabilityRouteStatus, str]:
    if cap.state is NodeCapabilityState.NEEDS_AUTH:
        return CapabilityRouteStatus.NEEDS_AUTH, "capability_needs_auth"
    if cap.state is NodeCapabilityState.NEEDS_SETUP:
        return CapabilityRouteStatus.NEEDS_SETUP, "capability_needs_setup"
    if cap.state is NodeCapabilityState.BLOCKED:
        return CapabilityRouteStatus.DEGRADED, "capability_blocked"
    if cap.state is NodeCapabilityState.DISABLED:
        return CapabilityRouteStatus.DEGRADED, "capability_disabled"
    if node.status is MeshNodeStatus.OFFLINE or cap.state is NodeCapabilityState.OFFLINE:
        return CapabilityRouteStatus.OFFLINE, "node_offline"
    if node.status is MeshNodeStatus.STALE:
        return CapabilityRouteStatus.DEGRADED, "node_stale"
    if require_dispatchable and not node.can_dispatch:
        return CapabilityRouteStatus.DEGRADED, "node_dispatch_forbidden"
    return CapabilityRouteStatus.DEGRADED, "capability_not_ready"


_NON_READY_PRIORITY: dict[CapabilityRouteStatus, int] = {
    CapabilityRouteStatus.NEEDS_AUTH: 0,
    CapabilityRouteStatus.NEEDS_SETUP: 1,
    CapabilityRouteStatus.DEGRADED: 2,
    CapabilityRouteStatus.OFFLINE: 3,
    CapabilityRouteStatus.NOT_FOUND: 4,
}


def _requires_approval(
    cap: NodeCapability,
    *,
    resolved_server: str | None,
    tool_name: str | None,
) -> bool:
    if cap.kind is NodeCapabilityKind.DESKTOP_CONTROL:
        return True
    if cap.risk_tier is NodeCapabilityRiskTier.HIGH_RISK:
        return True
    if cap.risk_tier is NodeCapabilityRiskTier.APPROVAL_REQUIRED:
        if cap.kind is not NodeCapabilityKind.MCP_SERVER:
            # Non-MCP approval requirements are never weakened by MCP policy mode.
            return True
        if get_current_mcp_policy_mode() == "approval":
            return True
        if resolved_server and tool_name:
            try:
                if mcp_manager.tool_always_asks(resolved_server, tool_name):
                    return True
            except Exception:
                return True
        return True
    return False


def resolve_capability_route(
    owner: AuthenticatedOperator,
    req: CapabilityRouteRequest,
    *,
    snapshot: DeviceMeshSnapshot | None = None,
    now: datetime | None = None,
) -> CapabilityRouteResult:
    """Resolve a capability selector strictly within ``owner``'s mesh snapshot (fail closed)."""
    clean_cap_id = req.capability_id.strip() if isinstance(req.capability_id, str) and req.capability_id.strip() else None
    clean_server = req.server_name.strip() if isinstance(req.server_name, str) and req.server_name.strip() else None
    clean_tool = req.tool_name.strip() if isinstance(req.tool_name, str) and req.tool_name.strip() else None
    clean_preferred = (
        req.preferred_node_id.strip()
        if isinstance(req.preferred_node_id, str) and req.preferred_node_id.strip()
        else None
    )

    if clean_cap_id is None and req.kind is None and clean_server is None and clean_tool is None:
        return CapabilityRouteResult(
            status=CapabilityRouteStatus.NOT_FOUND,
            reason_code="route_selector_required",
        )

    mesh = snapshot if snapshot is not None else build_device_mesh(owner, now=now)
    available_nodes = [
        node for node in mesh.nodes if node.paired and not node.revoked
    ]

    if clean_preferred is not None:
        available_nodes = [node for node in available_nodes if node.node_id == clean_preferred]
        if not available_nodes:
            # Uniform NOT_FOUND on unknown or cross-owner node IDs.
            return CapabilityRouteResult(
                status=CapabilityRouteStatus.NOT_FOUND,
                reason_code="node_not_found",
            )

    matches: list[tuple[MeshNodeSummary, NodeCapability]] = []
    for node in available_nodes:
        for cap in node.typed_capabilities:
            if _capability_matches(
                cap,
                capability_id=clean_cap_id,
                kind=req.kind,
                server_name=clean_server,
                tool_name=clean_tool,
            ):
                matches.append((node, cap))

    if not matches:
        return CapabilityRouteResult(
            status=CapabilityRouteStatus.NOT_FOUND,
            reason_code="capability_not_found",
        )

    mcp_disabled = get_current_mcp_policy_mode() == "disabled"
    candidates = tuple(_to_candidate(node, cap) for node, cap in matches)
    ready: list[tuple[MeshNodeSummary, NodeCapability]] = [
        (node, cap)
        for node, cap in matches
        if node.status is MeshNodeStatus.ONLINE
        and cap.state is NodeCapabilityState.READY
        and (not req.require_dispatchable or node.can_dispatch)
        and not (mcp_disabled and cap.kind is NodeCapabilityKind.MCP_SERVER)
    ]

    # Honor explicit edge server pinning before declaring ambiguity.
    if clean_server is not None and ready:
        pinned_node_id = mcp_manager.server_target_node_id(clean_server)
        if pinned_node_id is not None:
            pinned_ready = [(n, c) for n, c in ready if n.node_id == pinned_node_id]
            if not pinned_ready:
                return CapabilityRouteResult(
                    status=CapabilityRouteStatus.DEGRADED,
                    reason_code="node_target_mismatch",
                    server_name=clean_server,
                    tool_name=clean_tool,
                    candidates=candidates,
                )
            ready = pinned_ready

    if len(ready) > 1:
        return CapabilityRouteResult(
            status=CapabilityRouteStatus.AMBIGUOUS,
            reason_code="capability_route_ambiguous",
            server_name=clean_server,
            tool_name=clean_tool,
            candidates=tuple(_to_candidate(n, c) for n, c in ready),
        )

    if len(ready) == 1:
        node, cap = ready[0]
        resolved_server = (
            cap.display_name
            if cap.kind is NodeCapabilityKind.MCP_SERVER
            else clean_server
        )
        approval_needed = _requires_approval(
            cap,
            resolved_server=resolved_server,
            tool_name=clean_tool,
        )
        result_status = (
            CapabilityRouteStatus.APPROVAL_REQUIRED
            if (req.require_approval_check and approval_needed)
            else CapabilityRouteStatus.READY
        )
        reason_code = (
            "capability_approval_required"
            if result_status is CapabilityRouteStatus.APPROVAL_REQUIRED
            else "capability_ready"
        )
        return CapabilityRouteResult(
            status=result_status,
            reason_code=reason_code,
            target_node_id=node.node_id,
            target_node_label=node.label,
            target_node_kind=node.kind,
            capability_id=cap.id,
            capability_kind=cap.kind,
            capability_state=cap.state,
            server_name=resolved_server,
            tool_name=clean_tool,
            risk_tier=cap.risk_tier,
            requires_approval=approval_needed,
            candidates=candidates,
        )

    def _classify_match(node: MeshNodeSummary, cap: NodeCapability) -> tuple[CapabilityRouteStatus, str]:
        if mcp_disabled and cap.kind is NodeCapabilityKind.MCP_SERVER:
            return CapabilityRouteStatus.DEGRADED, "capability_disabled"
        return _classify_non_ready(node, cap, require_dispatchable=req.require_dispatchable)

    ranked = sorted(
        (
            (*_classify_match(node, cap), node, cap)
            for node, cap in matches
        ),
        key=lambda item: _NON_READY_PRIORITY.get(item[0], 99),
    )
    best_status, best_reason, best_node, best_cap = ranked[0]
    resolved_server = (
        best_cap.display_name
        if best_cap.kind is NodeCapabilityKind.MCP_SERVER
        else clean_server
    )
    return CapabilityRouteResult(
        status=best_status,
        reason_code=best_reason,
        target_node_id=best_node.node_id,
        target_node_label=best_node.label,
        target_node_kind=best_node.kind,
        capability_id=best_cap.id,
        capability_kind=best_cap.kind,
        capability_state=best_cap.state,
        server_name=resolved_server,
        tool_name=clean_tool,
        risk_tier=best_cap.risk_tier,
        requires_approval=_requires_approval(
            best_cap,
            resolved_server=resolved_server,
            tool_name=clean_tool,
        ),
        auth_hint=best_cap.auth_hint,
        setup_action=best_cap.setup_action,
        candidates=candidates,
    )


__all__ = [
    "CapabilityRouteCandidate",
    "CapabilityRouteRequest",
    "CapabilityRouteResult",
    "CapabilityRouteStatus",
    "resolve_capability_route",
]

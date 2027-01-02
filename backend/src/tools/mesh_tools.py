"""Device mesh inventory and governed targeted node invocation tools for chat."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import hashlib
import json
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TypeVar

from smolagents import tool  # type: ignore[import-untyped]
from sqlmodel import col, select

from src.approval.repository import approval_repository, fingerprint_tool_call
from src.approval.runtime import (
    get_current_session_id,
    get_current_trust_principal,
)
from src.auth.service import AuthenticatedOperator, local_root_marker_valid
from src.db import engine as db_engine
from src.db.models import OperatorIdentity, OperatorSession
from src.nodes.capability_router import (
    CapabilityRouteRequest,
    CapabilityRouteStatus,
    resolve_capability_route,
)
from src.nodes.mesh import (
    MAX_DISPATCH_ARGS_BYTES,
    MeshDispatchAction,
    MeshError,
    MeshNodeKind,
    MeshNodeStatus,
    NodeCapabilityKind,
    _has_sensitive_arg,
    build_device_mesh,
    dispatch_to_mesh_node,
    validate_edge_server_pinning,
)
from src.runtime_plugins.external_adapters import agent_tools_available
from src.security.trust_contract import AuthorityGrant, PrincipalType
from src.tools.mcp_manager import mcp_manager
from src.tools.policy import get_current_mcp_policy_mode
from src.tools.sensitive_arguments import withheld_paths
from src.utils.clock import get_clock

T = TypeVar("T")


@dataclass(frozen=True)
class _VerifiedOperator:
    operator: AuthenticatedOperator


def _run(coro: Coroutine[Any, Any, T]) -> T:
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, coro).result()


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _require_operator() -> _VerifiedOperator:
    principal = get_current_trust_principal()
    if principal is None:
        raise PermissionError("device_mesh_list requires an authenticated operator execution context.")

    principal_type = getattr(principal, "principal_type", None)
    is_operator = (
        principal_type is PrincipalType.OPERATOR
        if isinstance(principal_type, PrincipalType)
        else str(principal_type or "").lower() == PrincipalType.OPERATOR.value
    )
    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    conversation_session = str(get_current_session_id() or "").strip()
    principal_session = str(getattr(principal, "session_id", "") or "").strip()
    operator_session_id = str(getattr(principal, "operator_session_id", "") or "").strip()
    grants = {
        str(getattr(grant, "value", grant))
        for grant in (getattr(principal, "grants", ()) or ())
    }
    if not (
        is_operator
        and bool(getattr(principal, "authenticated", False))
        and not bool(getattr(principal, "revoked", False))
        and principal_id
        and operator_session_id
        and AuthorityGrant.CAPABILITY_EXECUTE.value in grants
    ):
        raise PermissionError(
            "device_mesh_list requires an active operator principal with capability_execute grant."
        )
    if not principal_session or not conversation_session or principal_session != conversation_session:
        raise PermissionError(
            "device_mesh_list runtime session does not match the authenticated principal."
        )

    async def _load_live_session() -> _VerifiedOperator:
        now = get_clock().now(timezone.utc)
        async with db_engine.get_session() as db:
            row = (
                await db.execute(
                    select(OperatorSession)
                    .where(col(OperatorSession.id) == operator_session_id)
                    .where(col(OperatorSession.principal_id) == principal_id)
                    .where(col(OperatorSession.is_bearer_tombstone) == False)  # noqa: E712
                    .where(col(OperatorSession.replaced_by_id).is_(None))
                    .where(col(OperatorSession.revoked_at).is_(None))
                    .limit(1)
                )
            ).scalars().first()
            identity = None
            if row is not None and row.operator_identity_id:
                identity = (
                    await db.execute(
                        select(OperatorIdentity)
                        .where(col(OperatorIdentity.id) == row.operator_identity_id)
                        .where(col(OperatorIdentity.revoked_at).is_(None))
                        .limit(1)
                    )
                ).scalars().first()
        if row is None or not local_root_marker_valid(row.token_hash):
            raise PermissionError("device_mesh_list requires a live, unrevoked operator session.")
        if identity is None:
            raise PermissionError("device_mesh_list requires a live, unrevoked operator identity.")
        idle_exp = _aware_utc(row.idle_expires_at)
        abs_exp = _aware_utc(row.absolute_expires_at)
        if idle_exp is None or abs_exp is None or now >= idle_exp or now >= abs_exp:
            raise PermissionError("device_mesh_list operator session has expired.")
        operator = AuthenticatedOperator(
            session_id=operator_session_id,
            principal=principal,
            idle_expires_at=idle_exp,
            absolute_expires_at=abs_exp,
            operator_identity_id=row.operator_identity_id,
        )
        return _VerifiedOperator(operator=operator)

    return _run(_load_live_session())


@tool
def device_mesh_list() -> str:
    """List the operator's paired devices, liveness status, platform, and advertised MCP servers.

    Read-only. Never returns credentials, tokens, or vault references.
    """
    verified = _require_operator()
    snapshot = build_device_mesh(verified.operator)
    return json.dumps(snapshot.to_dict(), ensure_ascii=False)


def _node_invoke_error(code: str, message: str, *, route_status: str | None = None) -> str:
    payload: dict[str, Any] = {
        "status": "refused",
        "reason_code": code,
        "message": message,
    }
    if route_status is not None:
        payload["route_status"] = route_status
    return json.dumps(payload, ensure_ascii=False)


def _node_invoke_digest(
    node_id: str,
    server_name: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[str, str]:
    canonical_payload = json.dumps(
        {
            "node_id": node_id,
            "server_name": server_name,
            "tool_name": tool_name,
            "arguments": arguments,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    payload_digest = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
    fingerprint = fingerprint_tool_call(
        "node_invoke",
        {
            "node_id": node_id,
            "server_name": server_name,
            "tool_name": tool_name,
            "payload_digest": payload_digest,
        },
    )
    return payload_digest, fingerprint


async def node_invoke_async(
    *,
    operator: AuthenticatedOperator,
    conversation_session_id: str,
    node_id: str = "",
    server_name: str = "",
    tool_name: str = "",
    arguments: str = "{}",
    confirmed: bool = False,
    approval_id: str = "",
    idempotency_key: str = "",
    capability_id: str = "",
    kind: str = "",
) -> str:
    """Governed async execution path for ``node_invoke`` with exact-digest ADR-044 approval.

    When ``node_id`` is omitted, resolves uniquely via ``resolve_capability_route`` and fails
    closed on ``AMBIGUOUS``, ``OFFLINE``, ``DEGRADED``, ``NEEDS_AUTH``, ``NEEDS_SETUP``, or ``NOT_FOUND``.
    """
    clean_node = str(node_id or "").strip()
    clean_server = str(server_name or "").strip()
    clean_tool = str(tool_name or "").strip()
    clean_approval_id = str(approval_id or "").strip()
    clean_idem = str(idempotency_key or "").strip()
    clean_cap_id = str(capability_id or "").strip()
    clean_kind_raw = str(kind or "").strip()

    snapshot = build_device_mesh(operator)

    if not clean_node:
        parsed_kind: NodeCapabilityKind | None = None
        if clean_kind_raw:
            try:
                parsed_kind = NodeCapabilityKind(clean_kind_raw.lower())
            except ValueError:
                return _node_invoke_error(
                    "capability_kind_invalid",
                    f"Unknown capability kind '{clean_kind_raw}'.",
                    route_status=CapabilityRouteStatus.NOT_FOUND.value,
                )
        if not (clean_cap_id or parsed_kind is not None or clean_server or clean_tool):
            return _node_invoke_error(
                "node_id_required",
                "node_id is required unless capability_id, kind, server_name, or tool_name uniquely resolves to a READY node.",
            )
        route = resolve_capability_route(
            operator,
            CapabilityRouteRequest(
                capability_id=clean_cap_id or None,
                kind=parsed_kind,
                server_name=clean_server or None,
                tool_name=clean_tool or None,
                require_dispatchable=True,
                require_approval_check=False,
            ),
            snapshot=snapshot,
        )
        if route.status is not CapabilityRouteStatus.READY or not route.target_node_id:
            return _node_invoke_error(
                route.reason_code,
                f"Auto-routing failed closed with status '{route.status.value}' ({route.reason_code}).",
                route_status=route.status.value,
            )
        clean_node = route.target_node_id
        if not clean_server and route.server_name:
            clean_server = route.server_name

    if not clean_server:
        return _node_invoke_error("server_name_required", "server_name is required.")
    if not clean_tool:
        return _node_invoke_error("tool_name_required", "tool_name is required.")

    raw_args = (arguments or "{}").strip() or "{}"
    try:
        parsed_args = json.loads(raw_args)
    except (TypeError, ValueError):
        return _node_invoke_error("node_dispatch_args_invalid", "arguments must be a valid JSON object.")
    if not isinstance(parsed_args, dict):
        return _node_invoke_error("node_dispatch_args_invalid", "arguments must be a JSON object.")
    try:
        encoded_args = json.dumps(parsed_args, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        return _node_invoke_error("node_dispatch_args_invalid", "arguments contain non-serializable values.")
    if len(encoded_args) > MAX_DISPATCH_ARGS_BYTES:
        return _node_invoke_error("node_dispatch_payload_too_large", "arguments exceed 16 KiB limit.")
    # Enforce full relay envelope size bound before creating or consuming any approval.
    envelope_probe: dict[str, Any] = {
        "server": clean_server,
        "tool": clean_tool,
        "arguments": parsed_args,
    }
    if clean_idem:
        envelope_probe["idempotency_key"] = clean_idem
    encoded_envelope = json.dumps(
        envelope_probe,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded_envelope) > MAX_DISPATCH_ARGS_BYTES:
        return _node_invoke_error("node_dispatch_payload_too_large", "relay envelope exceeds 16 KiB limit.")
    if withheld_paths(parsed_args) or _has_sensitive_arg(parsed_args):
        return _node_invoke_error("node_dispatch_sensitive_args_forbidden", "arguments contain sensitive paths or secrets.")

    target = next((n for n in snapshot.nodes if n.node_id == clean_node), None)
    if target is None:
        return _node_invoke_error("node_not_found", f"Node '{clean_node}' is not available to this operator.")
    if target.revoked or not target.paired:
        return _node_invoke_error("node_not_paired", f"Node '{clean_node}' is not paired or has been revoked.")
    if not target.can_dispatch:
        return _node_invoke_error("node_dispatch_forbidden", f"Node '{clean_node}' does not accept dispatch.")
    if target.status is not MeshNodeStatus.ONLINE:
        return _node_invoke_error("node_offline", f"Node '{clean_node}' is currently {target.status.value}.")

    if target.kind is MeshNodeKind.DESKTOP_DAEMON:
        pinned = mcp_manager.server_target_node_id(clean_server)
        if pinned is not None and pinned != target.node_id:
            return _node_invoke_error(
                "node_target_mismatch",
                f"Server '{clean_server}' is pinned to node '{pinned}', not '{target.node_id}'.",
            )
    if clean_server not in target.mcp_servers:
        return _node_invoke_error(
            "node_dispatch_server_not_on_node",
            f"MCP server '{clean_server}' is not configured or advertised on node '{clean_node}'.",
        )
    if target.kind is MeshNodeKind.DESKTOP_DAEMON:
        try:
            validate_edge_server_pinning(target, snapshot, clean_server)
        except MeshError as exc:
            return _node_invoke_error(exc.code, f"Edge server pinning check failed: {exc.code}.")

    if not agent_tools_available():
        return _node_invoke_error("mcp_adapter_seam_closed", "MCP adapter seam is closed.")

    policy_mode = get_current_mcp_policy_mode()
    if policy_mode == "disabled":
        return _node_invoke_error("mcp_policy_disabled", "MCP policy is disabled.")

    always_asks = bool(mcp_manager.tool_always_asks(clean_server, clean_tool))
    payload_digest, fingerprint = _node_invoke_digest(
        clean_node,
        clean_server,
        clean_tool,
        parsed_args,
    )

    approved_consumed = False
    if clean_approval_id:
        if not conversation_session_id:
            return _node_invoke_error(
                "approval_invalid_or_not_approved",
                "Active conversation session is required to consume an approval.",
            )
        async with db_engine.get_session() as db:
            approved_consumed = await approval_repository.consume_exact_in_session(
                db,
                clean_approval_id,
                tool_name="node_invoke",
                fingerprint=fingerprint,
                owner_principal_id=operator.principal.principal_id,
                operator_session_id=operator.session_id,
                conversation_id=conversation_session_id,
            )
        if not approved_consumed:
            return _node_invoke_error(
                "approval_invalid_or_not_approved",
                "Provided approval_id is missing, unapproved, expired, already consumed, or does not match this exact call.",
            )
    elif policy_mode == "approval" or always_asks or not confirmed:
        pending = await approval_repository.get_or_create_pending(
            session_id=conversation_session_id,
            tool_name="node_invoke",
            risk_level="high",
            summary=f"Invoke {clean_server}:{clean_tool} on {target.label} ({clean_node})",
            fingerprint=fingerprint,
            details={
                "conversation_id": conversation_session_id,
                "owner_principal_id": operator.principal.principal_id,
                "operator_session_id": operator.session_id,
                "node_id": clean_node,
                "node_label": target.label,
                "server_name": clean_server,
                "tool_name": clean_tool,
                "payload_digest": payload_digest,
                "risk_level": "high",
            },
        )
        return json.dumps(
            {
                "status": "approval_required",
                "approval_id": pending.id,
                "payload_digest": payload_digest,
                "fingerprint": fingerprint,
                "node_id": clean_node,
                "node_label": target.label,
                "server_name": clean_server,
                "tool_name": clean_tool,
                "reason_code": "node_dispatch_approval_required",
                "message": (
                    f"Operator approval is required before running {clean_server}:{clean_tool} "
                    f"on {target.label} ({clean_node})."
                ),
            },
            ensure_ascii=False,
        )

    try:
        result = await dispatch_to_mesh_node(
            operator,
            clean_node,
            action=MeshDispatchAction.MCP_TOOL,
            server_name=clean_server,
            tool_name=clean_tool,
            arguments=parsed_args,
            confirmed=True,
            idempotency_key=clean_idem or None,
            allow_approval_bypass=approved_consumed,
        )
    except MeshError as exc:
        return _node_invoke_error(exc.code, f"Node dispatch failed: {exc.code}.")

    return json.dumps(result.to_dict(), ensure_ascii=False)


@tool
def node_invoke(
    node_id: str = "",
    server_name: str = "",
    tool_name: str = "",
    arguments: str = "{}",
    confirmed: bool = False,
    approval_id: str = "",
    idempotency_key: str = "",
    capability_id: str = "",
    kind: str = "",
) -> str:
    """Invoke a configured MCP tool on a paired mesh node (Core or Edge).

    When ``node_id`` is omitted, auto-routes strictly when ``capability_id``, ``kind``,
    ``server_name``, or ``tool_name`` uniquely resolves to a READY node (failing closed on
    ambiguous, offline, degraded, needs_auth, or needs_setup results).

    When MCP policy requires approval, tool_always_asks is set, or confirmed is False,
    creates an exact-digest ApprovalRequest (ADR-044) and returns a structured
    approval_required payload instead of failing with HTTP 403.

    Args:
        node_id: Target node identifier from device_mesh_list (optional if auto-routed uniquely).
        server_name: Configured MCP server name hosted on the target node.
        tool_name: Tool name exposed by that MCP server.
        arguments: JSON object string of arguments for the tool (max 16 KiB).
        confirmed: Explicit confirmation flag (ignored when policy requires approval).
        approval_id: Approved exact-digest approval request ID from a prior approval_required response.
        idempotency_key: Optional idempotency key for write-ahead in_doubt protection on edge calls.
        capability_id: Optional typed capability ID used for auto-routing when node_id is omitted.
        kind: Optional capability kind used for auto-routing when node_id is omitted.
    """
    verified = _require_operator()
    session_id = str(get_current_session_id() or "").strip()
    return _run(
        node_invoke_async(
            operator=verified.operator,
            conversation_session_id=session_id,
            node_id=node_id,
            server_name=server_name,
            tool_name=tool_name,
            arguments=arguments,
            confirmed=confirmed,
            approval_id=approval_id,
            idempotency_key=idempotency_key,
            capability_id=capability_id,
            kind=kind,
        )
    )

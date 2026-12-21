"""Paired desktop daemon accessibility bridge over the P6 multi-device mesh (#1315)."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from typing import Any

from src.auth.service import AuthenticatedOperator
from src.nodes.mesh import (
    DeviceMeshSnapshot,
    MeshError,
    MeshNodeKind,
    MeshNodeStatus,
    MeshNodeSummary,
    build_device_mesh,
    dispatch_desktop_rpc_to_node,
)

from .models import (
    AccessibilityNode,
    AccessibilityTreeSnapshot,
    DesktopActionKind,
    DesktopActionRequest,
    DesktopControlErrorCode,
    DesktopDriverMode,
    ElementBounds,
)
from .service import (
    DesktopControlError,
    UnconfiguredDesktopAdapter,
    is_destructive_action,
)

DESKTOP_CONTROL_CAPABILITY = "desktop_control"


class DesktopRpcMethod(StrEnum):
    READ_TREE = "desktop.read_tree"
    PERFORM_ACTION = "desktop.perform_action"
    FRONTMOST_APP = "desktop.frontmost_app"


class DaemonRpcErrorCode(StrEnum):
    ADAPTER_UNAVAILABLE = "adapter_unavailable"
    TCC_PERMISSION_DENIED = "tcc_permission_denied"
    APP_NOT_ALLOWLISTED = "app_not_allowlisted"
    SENSITIVE_APP_BLOCKED = "sensitive_app_blocked"
    APP_NOT_FOUND = "app_not_found"
    ELEMENT_NOT_FOUND = "element_not_found"
    FOCUS_CHANGED_ABORT = "focus_changed_abort"
    KILL_SWITCH_REVOKED = "kill_switch_revoked"
    INVALID_COMMAND = "invalid_command"
    DRIVER_FAILURE = "driver_failure"


DesktopDaemonDispatcher = Callable[
    [MeshNodeSummary, DesktopRpcMethod, dict[str, Any]],
    Awaitable[dict[str, Any]],
]

_ACTIVE_DESKTOP_OPERATOR: ContextVar[AuthenticatedOperator | None] = ContextVar(
    "desktop_control_active_operator",
    default=None,
)


@contextmanager
def bind_desktop_operator(operator: AuthenticatedOperator | None) -> Iterator[None]:
    """Bind the authenticated operator for the duration of one desktop-control request."""
    token = _ACTIVE_DESKTOP_OPERATOR.set(operator)
    try:
        yield
    finally:
        _ACTIVE_DESKTOP_OPERATOR.reset(token)


def _parse_bounds(raw: Any) -> ElementBounds | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        return None
    try:
        return ElementBounds(
            x=float(raw["x"]),
            y=float(raw["y"]),
            width=float(raw["width"]),
            height=float(raw["height"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _parse_node(raw: Any, *, depth: int = 0) -> AccessibilityNode:
    if depth > 12 or not isinstance(raw, Mapping):
        raise DesktopControlError(
            DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
            "Daemon returned malformed accessibility node.",
            status_code=502,
        )
    raw_children = raw.get("children")
    if raw_children is None:
        raw_children = []
    if not isinstance(raw_children, list):
        raise DesktopControlError(
            DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
            "Daemon returned malformed accessibility children list.",
            status_code=502,
        )
    raw_enabled = raw.get("enabled", True)
    if type(raw_enabled) is not bool:
        raise DesktopControlError(
            DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
            "Daemon returned non-boolean enabled flag on accessibility node.",
            status_code=502,
        )
    children = tuple(_parse_node(child, depth=depth + 1) for child in raw_children[:64])
    try:
        return AccessibilityNode(
            element_id=str(raw["element_id"]),
            role=str(raw["role"]),
            label=str(raw.get("label") or ""),
            enabled=raw_enabled,
            bounds=_parse_bounds(raw.get("bounds")),
            children=children,
        )
    except Exception as exc:
        raise DesktopControlError(
            DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
            "Daemon returned invalid accessibility node fields.",
            status_code=502,
        ) from exc


def _parse_tree_snapshot(raw: Mapping[str, Any], *, expected_app_id: str) -> AccessibilityTreeSnapshot:
    app_id = str(raw.get("app_id") or "").strip()
    if app_id != expected_app_id:
        raise DesktopControlError(
            DesktopControlErrorCode.APP_NOT_FOUND,
            f"Daemon accessibility snapshot app '{app_id}' did not match requested app '{expected_app_id}'.",
            status_code=409,
        )
    raw_nodes = raw.get("nodes")
    if not isinstance(raw_nodes, list):
        raise DesktopControlError(
            DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
            "Daemon returned malformed accessibility tree nodes.",
            status_code=502,
        )
    nodes = tuple(_parse_node(item) for item in raw_nodes[:256])
    return AccessibilityTreeSnapshot(
        app_id=app_id,
        window_title=str(raw.get("window_title") or "")[:256],
        nodes=nodes,
    )


def _raise_for_daemon_error(code: str, message: str) -> None:
    cleaned = code.strip().lower()
    safe_msg = (message or cleaned or "Desktop daemon refused the request.")[:240]
    if cleaned == DaemonRpcErrorCode.FOCUS_CHANGED_ABORT.value:
        raise DesktopControlError(DesktopControlErrorCode.FOCUS_CHANGED_ABORT, safe_msg, status_code=409)
    if cleaned == DaemonRpcErrorCode.TCC_PERMISSION_DENIED.value:
        raise DesktopControlError(DesktopControlErrorCode.TCC_PERMISSION_DENIED, safe_msg, status_code=403)
    if cleaned in (
        DaemonRpcErrorCode.APP_NOT_ALLOWLISTED.value,
        DaemonRpcErrorCode.SENSITIVE_APP_BLOCKED.value,
    ):
        raise DesktopControlError(DesktopControlErrorCode.GRANT_DENIED, safe_msg, status_code=403)
    if cleaned in (
        DaemonRpcErrorCode.APP_NOT_FOUND.value,
        DaemonRpcErrorCode.ELEMENT_NOT_FOUND.value,
    ):
        raise DesktopControlError(DesktopControlErrorCode.APP_NOT_FOUND, safe_msg, status_code=404)
    if cleaned == DaemonRpcErrorCode.KILL_SWITCH_REVOKED.value:
        raise DesktopControlError(DesktopControlErrorCode.LANE_REVOKED, safe_msg, status_code=409)
    if cleaned == DaemonRpcErrorCode.INVALID_COMMAND.value:
        raise DesktopControlError(DesktopControlErrorCode.ACTION_INVALID, safe_msg, status_code=422)
    raise DesktopControlError(DesktopControlErrorCode.ADAPTER_UNAVAILABLE, safe_msg, status_code=503)


def _unwrap_rpc_result(response: Mapping[str, Any]) -> Mapping[str, Any]:
    """Strictly unwrap a typed DesktopRpcResponse; fail closed on any missing or malformed envelope."""
    status = response.get("status")
    if status == "error":
        _raise_for_daemon_error(
            str(response.get("code") or "driver_failure"),
            str(response.get("message") or ""),
        )
    if status != "ok":
        raise DesktopControlError(
            DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
            "Desktop daemon returned malformed RPC envelope without ok/error status.",
            status_code=502,
        )
    result = response.get("result")
    if not isinstance(result, Mapping):
        raise DesktopControlError(
            DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
            "Desktop daemon returned malformed RPC envelope without result object.",
            status_code=502,
        )
    return result


class DaemonAccessibilityAdapter:
    """Routes desktop accessibility commands to a paired online seraph-daemon node over P6 mesh.

    Fails closed via ``UnconfiguredDesktopAdapter`` (HTTP 503) whenever no opted-in desktop daemon
    advertising the ``desktop_control`` capability is paired and online for the operator.
    """

    def __init__(
        self,
        *,
        owner: AuthenticatedOperator | None = None,
        mesh_provider: Callable[[], DeviceMeshSnapshot | None] | None = None,
        dispatcher: DesktopDaemonDispatcher | None = None,
        rpc_caller: Callable[[MeshNodeSummary, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        preferred_node_id: str | None = None,
    ) -> None:
        self._owner = owner
        self._mesh_provider = mesh_provider
        self._dispatcher = dispatcher
        self._rpc_caller = rpc_caller
        self._preferred_node_id = preferred_node_id
        self._revoked = False
        self._unconfigured = UnconfiguredDesktopAdapter()

    def _current_owner(self) -> AuthenticatedOperator | None:
        return self._owner if self._owner is not None else _ACTIVE_DESKTOP_OPERATOR.get()

    def _select_node(self) -> MeshNodeSummary | None:
        if self._revoked:
            return None
        snapshot: DeviceMeshSnapshot | None = None
        if self._mesh_provider is not None:
            snapshot = self._mesh_provider()
        else:
            owner = self._current_owner()
            if owner is None:
                return None
            try:
                snapshot = build_device_mesh(owner)
            except Exception:
                return None
        if snapshot is None:
            return None
        for node in snapshot.nodes:
            if node.kind is not MeshNodeKind.DESKTOP_DAEMON:
                continue
            if not node.paired or node.revoked or not node.can_dispatch:
                continue
            if node.status is not MeshNodeStatus.ONLINE:
                continue
            if DESKTOP_CONTROL_CAPABILITY not in node.capabilities:
                continue
            if self._preferred_node_id and node.node_id != self._preferred_node_id:
                continue
            return node
        return None

    def adapter_status(self) -> tuple[bool, DesktopDriverMode, str | None, str | None]:
        """Single-snapshot adapter posture to avoid repeated mesh scans during status()."""
        node = self._select_node()
        if node is None:
            return False, DesktopDriverMode.UNCONFIGURED, None, None
        return True, DesktopDriverMode.PAIRED_DAEMON, node.node_id, node.platform.value

    @property
    def available(self) -> bool:
        return self._select_node() is not None

    @property
    def driver_mode(self) -> DesktopDriverMode:
        return DesktopDriverMode.PAIRED_DAEMON if self.available else DesktopDriverMode.UNCONFIGURED

    @property
    def paired_node_id(self) -> str | None:
        node = self._select_node()
        return node.node_id if node is not None else None

    @property
    def paired_node_platform(self) -> str | None:
        node = self._select_node()
        return node.platform.value if node is not None else None

    def revoke(self) -> None:
        """Instant kill-switch: immediately refuse any further daemon dispatches."""
        self._revoked = True

    def reset(self) -> None:
        """Clear kill-switch after lane reset."""
        self._revoked = False

    async def _dispatch(
        self,
        node: MeshNodeSummary,
        method: DesktopRpcMethod,
        params: dict[str, Any],
    ) -> Mapping[str, Any]:
        if self._revoked:
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_REVOKED,
                "Desktop control kill-switch is active.",
                status_code=409,
            )
        if self._dispatcher is not None:
            raw = await self._dispatcher(node, method, params)
            if self._revoked:
                raise DesktopControlError(
                    DesktopControlErrorCode.LANE_REVOKED,
                    "Desktop control was revoked during daemon dispatch.",
                    status_code=409,
                )
            if not isinstance(raw, Mapping):
                raise DesktopControlError(
                    DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
                    "Desktop daemon returned a non-object RPC payload.",
                    status_code=502,
                )
            return _unwrap_rpc_result(raw)

        owner = self._current_owner()
        if owner is None:
            raise DesktopControlError(
                DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
                "No authenticated operator context is bound for desktop daemon dispatch.",
                status_code=503,
            )
        try:
            raw = await dispatch_desktop_rpc_to_node(
                owner,
                node.node_id,
                method=method.value,
                params=params,
                rpc_caller=self._rpc_caller,
            )
        except MeshError as exc:
            status_code = (
                504
                if exc.status_code == 504
                else 503
                if exc.status_code in (404, 409, 502, 503)
                else exc.status_code
            )
            raise DesktopControlError(
                DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
                f"Paired desktop daemon dispatch refused ({exc.code}).",
                status_code=status_code,
            ) from exc

        if self._revoked:
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_REVOKED,
                "Desktop control was revoked during daemon dispatch.",
                status_code=409,
            )
        return _unwrap_rpc_result(raw)

    async def read_tree(self, app_id: str) -> AccessibilityTreeSnapshot:
        if self._revoked:
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_REVOKED,
                "Desktop control kill-switch is active.",
                status_code=409,
            )
        node = self._select_node()
        if node is None:
            return await self._unconfigured.read_tree(app_id)
        result = await self._dispatch(node, DesktopRpcMethod.READ_TREE, {"app_id": app_id})
        return _parse_tree_snapshot(result, expected_app_id=app_id)

    async def perform_action_request(self, req: DesktopActionRequest) -> None:
        if self._revoked:
            raise DesktopControlError(
                DesktopControlErrorCode.LANE_REVOKED,
                "Desktop control kill-switch is active.",
                status_code=409,
            )
        if is_destructive_action(
            action_kind=req.action_kind,
            element_id=req.element_id,
            destructive=req.destructive,
        ) and not req.screenshot_preview_sha256:
            raise DesktopControlError(
                DesktopControlErrorCode.SCREENSHOT_PREVIEW_REQUIRED,
                "Destructive desktop actions require a verified screenshot preview digest.",
                status_code=403,
            )
        node = self._select_node()
        if node is None:
            await self._unconfigured.perform_action(
                req.app_id,
                req.action_kind,
                req.element_id,
                req.text,
            )
            return

        # Forward approval proof digest (never raw secret keys; token digest binds the minted approval).
        approval_proof = (
            hashlib.sha256(req.approval_token.encode("ascii")).hexdigest()
            if req.approval_token
            else None
        )
        params: dict[str, Any] = {
            "app_id": req.app_id,
            "action_kind": req.action_kind.value,
            "element_id": req.element_id,
            "text": req.text,
            "idempotency_key": req.idempotency_key,
            "approval_token": approval_proof,
            "approval_expires_at": req.approval_expires_at,
            "destructive": req.destructive,
            "screenshot_preview_sha256": req.screenshot_preview_sha256,
        }
        result = await self._dispatch(node, DesktopRpcMethod.PERFORM_ACTION, params)

        # Fail closed on missing or mismatched execution receipt fields.
        if result.get("executed") is not True:
            raise DesktopControlError(
                DesktopControlErrorCode.FOCUS_CHANGED_ABORT,
                "Desktop daemon did not confirm action execution.",
                status_code=409,
            )
        if result.get("app_id") != req.app_id:
            raise DesktopControlError(
                DesktopControlErrorCode.FOCUS_CHANGED_ABORT,
                f"Desktop daemon receipt app '{result.get('app_id')}' did not match '{req.app_id}'.",
                status_code=409,
            )
        if result.get("idempotency_key") != req.idempotency_key:
            raise DesktopControlError(
                DesktopControlErrorCode.ADAPTER_UNAVAILABLE,
                "Desktop daemon receipt idempotency_key did not match request.",
                status_code=502,
            )
        if result.get("frontmost_app_verified") != req.app_id:
            raise DesktopControlError(
                DesktopControlErrorCode.FOCUS_CHANGED_ABORT,
                f"Frontmost application shifted to '{result.get('frontmost_app_verified')}' while targeting '{req.app_id}'.",
                status_code=409,
            )

    async def perform_action(
        self,
        app_id: str,
        action_kind: DesktopActionKind,
        element_id: str,
        text: str,
    ) -> None:
        req = DesktopActionRequest(
            app_id=app_id,
            action_kind=action_kind,
            element_id=element_id,
            text=text,
            idempotency_key=f"direct-{uuid.uuid4().hex}",
        )
        await self.perform_action_request(req)

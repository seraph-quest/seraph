"""Deterministic tests for Slice P6: Multi-Device Mesh Grid & Targeted Node Dispatch."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from src.api import nodes as nodes_api
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.auth.coach_phone import CoachPhoneOperator
from src.auth.service import AuthenticatedOperator
from src.db.engine import get_session
from src.db.models import OperatorIdentity, OperatorSession
from src.extensions.node_adapters import NodeAdapterInventoryEntry
from src.extensions.paired_edge import DEFAULT_NODE_EXTENSION_ID, DEFAULT_NODE_REFERENCE, current_pairing
from src.extensions.state import (
    load_extension_state_payload,
    save_extension_state_payload,
    set_node_adapter_pairing_entry,
)
from src.nodes.mesh import (
    CORE_HOST_NODE_ID,
    MAX_DISPATCH_ARGS_BYTES,
    MAX_DISPATCH_OUTPUT_CHARS,
    MeshDispatchAction,
    MeshDispatchStatus,
    MeshError,
    MeshNodeKind,
    MeshNodeStatus,
    MeshPlatform,
    _bound_output,
    build_device_mesh,
    dispatch_to_mesh_node,
    normalize_platform,
    sanitize_edge_mcp_servers,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.mcp_manager import MCPManager
from src.tools.mesh_tools import device_mesh_list
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")


def _make_operator(principal_id: str, session_id: str, identity_id: str, now: datetime) -> AuthenticatedOperator:
    principal = TrustPrincipal(
        principal_id=principal_id,
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        revoked=False,
        session_id=session_id,
        operator_session_id=session_id,
        grants=frozenset({AuthorityGrant.CAPABILITY_EXECUTE}),
    )
    return AuthenticatedOperator(
        session_id=session_id,
        principal=principal,
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=2),
        operator_identity_id=identity_id,
    )


def _seed_desktop_pairing(
    *,
    owner_principal_id: str,
    device_id: str,
    pairing_id: str,
    last_seen_at: datetime | None,
    revoked: bool = False,
    platform: str = "macos",
    advertised_mcp_servers: list[str] | None = None,
    degraded_state: str | None = None,
    spool_count: int = 0,
    spool_bytes: int = 0,
) -> None:
    payload = load_extension_state_payload()
    entry = {
        "owner_principal_id": owner_principal_id,
        "device_id": device_id,
        "pairing_id": pairing_id,
        "label": "Work Mac",
        "pairing_state": "revoked" if revoked else "paired",
        "revoked": revoked,
        "paired_at": "2026-12-19T10:00:00Z",
        "last_seen_at": last_seen_at.isoformat() if last_seen_at else None,
        "platform": platform,
        "advertised_mcp_servers": [] if advertised_mcp_servers is None else advertised_mcp_servers,
        "degraded_state": degraded_state,
        "spool_count": spool_count,
        "spool_bytes": spool_bytes,
    }
    set_node_adapter_pairing_entry(
        payload,
        extension_id=DEFAULT_NODE_EXTENSION_ID,
        reference=DEFAULT_NODE_REFERENCE,
        name="openclaw-device",
        pairing=entry,
    )
    save_extension_state_payload(payload, expected_revision=int(payload.get("revision") or 0))


def _fake_desktop_inventory(state_payload: dict) -> list[NodeAdapterInventoryEntry]:
    entry, _ = current_pairing(
        state_payload,
        extension_id=DEFAULT_NODE_EXTENSION_ID,
        reference=DEFAULT_NODE_REFERENCE,
        name="openclaw-device",
    )
    revoked = bool(entry.get("revoked")) or str(entry.get("pairing_state") or "") == "revoked"
    paired = bool(entry) and not revoked
    return [
        NodeAdapterInventoryEntry(
            extension_id=DEFAULT_NODE_EXTENSION_ID,
            name="openclaw-device",
            adapter_kind="device",
            description="Test desktop daemon bridge",
            enabled=True,
            configured=True,
            config_keys=(),
            capabilities=("media.ingest",),
            requires_network=False,
            requires_daemon=True,
            runtime_state="paired_staged" if paired else "unpaired_staged",
            pairing_state="revoked" if revoked else "paired" if paired else "unpaired",
            trust_state="trusted" if paired else "unpaired",
            paired=paired,
            revoked=revoked,
            pairing=dict(entry),
            safe_follow_up_ready=paired,
            presence_contract={"status": "ok"},
            reference=DEFAULT_NODE_REFERENCE,
        )
    ]


def test_normalize_platform_sanitize_and_bound_output():
    assert normalize_platform("darwin") is MeshPlatform.MACOS
    assert normalize_platform("macOS") is MeshPlatform.MACOS
    assert normalize_platform("linux") is MeshPlatform.LINUX
    assert normalize_platform("iOS") is MeshPlatform.IOS
    assert normalize_platform("plan9") is MeshPlatform.UNKNOWN
    assert normalize_platform(None) is MeshPlatform.UNKNOWN

    sanitized = sanitize_edge_mcp_servers(
        ["apple-edge", "apple-edge", "../evil", "bad space", "ok_srv.1", 123]
    )
    assert sanitized == ["apple-edge", "ok_srv.1"]

    # Pydantic rejects >64-char server names on EdgeIngressRequest
    with pytest.raises(ValidationError):
        nodes_api.EdgeIngressRequest(
            device_id="mac-1",
            pairing_id="pair-1",
            request_id="req-1",
            sequence=1,
            captured_at=datetime(2026, 12, 19, tzinfo=timezone.utc),
            content_hash="sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            content_size=0,
            edge_mcp_servers=["a" * 65],
        )

    # _bound_output redacts structured secrets & inline patterns without truncating at 197 chars
    # and without corrupting ordinary strings like "task-123" or "disk-usage".
    long_body = "task-123 disk-usage " + ("x" * 500)
    redacted_json = json.loads(
        _bound_output(
            {
                "token": "sk-testsecret1234567890",
                "nested": {"note": "Authorization: Bearer abc.def vault://my-secret task-123"},
                "body": long_body,
            }
        )
    )
    assert redacted_json["token"] == "[redacted]"
    assert "abc.def" not in redacted_json["nested"]["note"]
    assert "vault://" not in redacted_json["nested"]["note"]
    assert "task-123" in redacted_json["nested"]["note"]
    assert redacted_json["body"] == long_body

    # Also redacts JSON-encoded string responses and enforces MAX_DISPATCH_OUTPUT_CHARS
    redacted_str = _bound_output(json.dumps({"api_key": "ghp_testtoken1234567890", "ok": True}))
    assert "ghp_testtoken1234567890" not in redacted_str
    assert "[redacted]" in redacted_str
    capped = _bound_output("z" * (MAX_DISPATCH_OUTPUT_CHARS + 500))
    assert capped.endswith("...[truncated]")
    assert len(capped) == MAX_DISPATCH_OUTPUT_CHARS + len("...[truncated]")

    from src.nodes.mesh import _has_sensitive_arg

    assert _has_sensitive_arg({"task": "task-123", "author": "alice", "value": "hello", "header": "Title"}) is False
    assert _has_sensitive_arg({"api_key": "something"}) is True
    assert _has_sensitive_arg({"note": "sk-testsecret1234567890"}) is True


def test_mcp_manager_server_location_matches_host_sync_shape():
    mgr = MCPManager.__new__(MCPManager)
    mgr._status = {
        "github": {"status": "connected", "error": None, "location": "core"},
        "apple-edge": {"status": "connected", "error": None, "location": "edge"},
    }
    mgr._config = {
        "github": {"url": "mcp-host://github", "enabled": True, "source": "seraph_mcp_host"},
        "apple-edge": {"url": "mcp-host://apple-edge", "enabled": True, "source": "seraph_mcp_host"},
    }
    mgr._tools = {}
    mgr._clients = {}
    mgr._host_synced_servers = set()
    assert mgr.server_location("github") == "core"
    assert mgr.server_location("apple-edge") == "edge"
    assert mgr.server_location("missing") == "core"
    cfg_by_name = {entry["name"]: entry for entry in mgr.get_config()}
    assert cfg_by_name["github"]["location"] == "core"
    assert cfg_by_name["apple-edge"]["location"] == "edge"


def test_mesh_aggregation_fail_closed_empty_edge_liveness_and_isolation(tmp_path, monkeypatch, fake_clock):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    now = fake_clock.now(timezone.utc)
    alice = _make_operator("op:alice", "sess-a", "id-a", now)
    bob = _make_operator("op:bob", "sess-b", "id-b", now)

    _seed_desktop_pairing(
        owner_principal_id="op:alice",
        device_id="mac-alice-1",
        pairing_id="pair-alice-1",
        last_seen_at=now,
        platform="darwin",
        advertised_mcp_servers=[],  # Explicitly empty -> must NOT inherit all host edge servers!
        degraded_state="capture_paused",
        spool_count=True,  # type: ignore[arg-type]  # bool must coerce to 0
        spool_bytes=4096,
    )

    monkeypatch.setattr("src.nodes.mesh._load_node_inventory", _fake_desktop_inventory)
    monkeypatch.setattr(
        "src.nodes.mesh.list_coach_phone_pairings",
        lambda op: (
            [{"pairing_id": "pairing-11111111111111111111111111111111", "label": "Alice iPhone", "revoked": False}]
            if op.principal.principal_id == "op:alice"
            else []
        ),
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._status",
        {
            "github": {"status": "connected", "location": "core"},
            "apple-edge": {"status": "connected", "location": "edge"},
        },
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._config",
        {
            "github": {"enabled": True, "source": "seraph_mcp_host"},
            "apple-edge": {"enabled": True, "source": "seraph_mcp_host"},
            "disabled-edge": {"enabled": False, "source": "seraph_mcp_host", "location": "edge"},
        },
    )

    # Empty advertised_mcp_servers -> ZERO edge servers & action_authority=False
    snap_empty = build_device_mesh(alice, now=now)
    mac_empty = {n.node_id: n for n in snap_empty.nodes}["mac-alice-1"]
    assert mac_empty.mcp_servers == ()
    assert mac_empty.action_authority is False
    assert mac_empty.spool_count == 0
    assert mac_empty.spool_bytes == 4096

    # Explicit advertisement intersects strictly with enabled host edge servers
    _seed_desktop_pairing(
        owner_principal_id="op:alice",
        device_id="mac-alice-1",
        pairing_id="pair-alice-1",
        last_seen_at=now,
        platform="darwin",
        advertised_mcp_servers=["apple-edge", "unconfigured-edge"],
    )
    snap_online = build_device_mesh(alice, now=now)
    by_id = {n.node_id: n for n in snap_online.nodes}
    assert by_id[CORE_HOST_NODE_ID].mcp_servers == ("github",)
    mac = by_id["mac-alice-1"]
    assert mac.kind is MeshNodeKind.DESKTOP_DAEMON
    assert mac.platform is MeshPlatform.MACOS
    assert mac.status is MeshNodeStatus.ONLINE
    assert mac.mcp_servers == ("apple-edge",)
    assert mac.action_authority is True

    phone = by_id["phone:pairing-11111111111111111111111111111111"]
    assert phone.kind is MeshNodeKind.COACH_PHONE
    assert phone.can_dispatch is False
    assert phone.can_revoke is True

    serialized = json.dumps(snap_online.to_dict())
    assert "credential" not in serialized
    assert "vault://" not in serialized

    # Advance 10m -> STALE; advance 40m -> OFFLINE
    fake_clock.advance(600)
    assert {n.node_id: n for n in build_device_mesh(alice).nodes}["mac-alice-1"].status is MeshNodeStatus.STALE

    fake_clock.advance(1800)
    mac_off = {n.node_id: n for n in build_device_mesh(alice).nodes}["mac-alice-1"]
    assert mac_off.status is MeshNodeStatus.OFFLINE
    assert mac_off.action_authority is False

    # Owner isolation: Bob does NOT see Alice's desktop daemon or phone
    bob_ids = {n.node_id for n in build_device_mesh(bob).nodes}
    assert "mac-alice-1" not in bob_ids
    assert "phone:pairing-11111111111111111111111111111111" not in bob_ids


@pytest.mark.asyncio
async def test_targeted_dispatch_gates_redaction_and_offloop_execution(db, tmp_path, monkeypatch, fake_clock):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))
    now = fake_clock.now(timezone.utc)
    alice = _make_operator("op:alice", "sess-a", "id-a", now)
    bob = _make_operator("op:bob", "sess-b", "id-b", now)

    _seed_desktop_pairing(
        owner_principal_id="op:alice",
        device_id="mac-alice-1",
        pairing_id="pair-alice-1",
        last_seen_at=now,
        platform="macos",
        advertised_mcp_servers=["apple-edge"],
    )

    monkeypatch.setattr("src.nodes.mesh._load_node_inventory", _fake_desktop_inventory)
    monkeypatch.setattr(
        "src.nodes.mesh.list_coach_phone_pairings",
        lambda op: (
            [{"pairing_id": "pairing-22222222222222222222222222222222", "label": "Phone", "revoked": False}]
            if op.principal.principal_id == "op:alice"
            else []
        ),
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._status",
        {
            "github": {"status": "connected", "location": "core"},
            "apple-edge": {"status": "connected", "location": "edge"},
        },
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._config",
        {
            "github": {"enabled": True, "source": "seraph_mcp_host"},
            "apple-edge": {"enabled": True, "source": "seraph_mcp_host"},
        },
    )
    monkeypatch.setattr("src.nodes.mesh.agent_tools_available", lambda: True)
    monkeypatch.setattr("src.nodes.mesh.mcp_manager.tool_always_asks", lambda _s, _t: False)

    caller_thread_ids: list[int] = []
    main_thread_id = threading.get_ident()

    class _SyncTool:
        name = "repo_search"

        def forward(self, **kwargs):
            caller_thread_ids.append(threading.get_ident())
            return {"token": "sk-testsecret1234567890", "items": kwargs.get("limit", 0)}

    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager.get_server_tools",
        lambda name: [SimpleNamespace(name="reminders_list")] if name == "apple-edge" else [_SyncTool()],
    )
    monkeypatch.setattr("src.nodes.mesh.get_current_mcp_policy_mode", lambda: "full")

    # Cross-owner -> 404
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(bob, "mac-alice-1", action=MeshDispatchAction.PING)
    assert exc.value.status_code == 404

    # Phone -> 403
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(alice, "phone:pairing-22222222222222222222222222222222", action=MeshDispatchAction.PING)
    assert exc.value.status_code == 403

    # Online ping -> COMPLETED
    ping_res = await dispatch_to_mesh_node(alice, "mac-alice-1", action=MeshDispatchAction.PING)
    assert ping_res.status is MeshDispatchStatus.COMPLETED

    # Unconfirmed / non-dict / NaN / oversized / sensitive args fail closed
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="reminders_list", confirmed=False)
    assert exc.value.code == "node_dispatch_confirmation_required"

    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(
            alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="reminders_list", arguments=["bad"], confirmed=True  # type: ignore[arg-type]
        )
    assert exc.value.code == "node_dispatch_args_invalid"

    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(
            alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="reminders_list", arguments={"x": float("nan")}, confirmed=True
        )
    assert exc.value.code == "node_dispatch_args_invalid"

    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(
            alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="reminders_list", arguments={"blob": "x" * (MAX_DISPATCH_ARGS_BYTES + 1)}, confirmed=True
        )
    assert exc.value.status_code == 413

    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(
            alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="reminders_list", arguments={"api_key": "secret"}, confirmed=True
        )
    assert exc.value.code == "node_dispatch_sensitive_args_forbidden"

    # Seam closed -> 503
    monkeypatch.setattr("src.nodes.mesh.agent_tools_available", lambda: False)
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="reminders_list", confirmed=True)
    assert exc.value.code == "mcp_adapter_seam_closed"
    monkeypatch.setattr("src.nodes.mesh.agent_tools_available", lambda: True)

    # policy_mode == "disabled" and "approval" both fail closed
    monkeypatch.setattr("src.nodes.mesh.get_current_mcp_policy_mode", lambda: "disabled")
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="reminders_list", confirmed=True)
    assert exc.value.code == "mcp_policy_disabled"

    monkeypatch.setattr("src.nodes.mesh.get_current_mcp_policy_mode", lambda: "approval")
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="reminders_list", confirmed=True)
    assert exc.value.code == "node_dispatch_approval_required"
    monkeypatch.setattr("src.nodes.mesh.get_current_mcp_policy_mode", lambda: "full")

    # tool_always_asks fails closed
    monkeypatch.setattr("src.nodes.mesh.mcp_manager.tool_always_asks", lambda _s, _t: True)
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="reminders_list", confirmed=True)
    assert exc.value.code == "node_dispatch_approval_required"
    monkeypatch.setattr("src.nodes.mesh.mcp_manager.tool_always_asks", lambda _s, _t: False)

    # Wrong location tool (core tool targeted at edge node) -> 403
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(alice, "mac-alice-1", action=MeshDispatchAction.MCP_TOOL, tool_name="repo_search", confirmed=True)
    assert exc.value.code == "node_dispatch_tool_not_on_node"

    # Core host default sync forward() runs off the event-loop thread and redacts secrets in output
    core_res = await dispatch_to_mesh_node(
        alice,
        "core-host",
        action=MeshDispatchAction.MCP_TOOL,
        tool_name="repo_search",
        arguments={"limit": 5, "task": "task-123", "author": "alice", "value": "hello", "header": "Title"},
        confirmed=True,
    )
    assert core_res.status is MeshDispatchStatus.COMPLETED
    assert core_res.server_name == "github"
    assert caller_thread_ids and caller_thread_ids[0] != main_thread_id
    parsed_core = json.loads(core_res.output or "{}")
    assert parsed_core == {"token": "[redacted]", "items": 5}

    # Desktop daemon routes through the relay (edge.mcp_call_tool) and redacts secrets in output
    relay_calls: list[tuple[str, str, dict]] = []

    async def _fake_relay(node, method, params):
        relay_calls.append((node.node_id, method, params))
        return {
            "status": "ok",
            "result": {"token": "sk-testsecret1234567890", "items": params["arguments"].get("limit", 0)},
        }

    res = await dispatch_to_mesh_node(
        alice,
        "mac-alice-1",
        action=MeshDispatchAction.MCP_TOOL,
        tool_name="reminders_list",
        arguments={"limit": 5, "task": "task-123", "author": "alice", "value": "hello", "header": "Title"},
        confirmed=True,
        rpc_caller=_fake_relay,
    )
    assert res.status is MeshDispatchStatus.COMPLETED
    assert res.server_name == "apple-edge"
    assert relay_calls and relay_calls[0][0] == "mac-alice-1"
    assert relay_calls[0][1] == "edge.mcp_call_tool"
    parsed_out = json.loads(res.output or "{}")
    assert parsed_out == {"token": "[redacted]", "items": 5}

    # Offline / Stale ping -> UNAVAILABLE; Revoked -> 409
    fake_clock.advance(600)
    stale_ping = await dispatch_to_mesh_node(alice, "mac-alice-1", action=MeshDispatchAction.PING)
    assert stale_ping.status is MeshDispatchStatus.UNAVAILABLE
    assert stale_ping.reason_code == "node_not_online"

    _seed_desktop_pairing(
        owner_principal_id="op:alice",
        device_id="mac-alice-1",
        pairing_id="pair-alice-1",
        last_seen_at=now,
        revoked=True,
    )
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(alice, "mac-alice-1", action=MeshDispatchAction.PING)
    assert exc.value.status_code == 409
    assert exc.value.code == "node_not_paired"


@pytest.mark.asyncio
async def test_nodes_mesh_api_phone_lockout_and_chat_tool_live_identity(client, db, tmp_path, monkeypatch, fake_clock):
    monkeypatch.setattr("config.settings.settings.workspace_dir", str(tmp_path))

    # API roundtrip as authenticated operator
    mesh_resp = await client.get("/api/nodes/mesh")
    assert mesh_resp.status_code == 200, mesh_resp.text
    assert mesh_resp.headers.get("cache-control") == "no-store"
    assert any(n["node_id"] == CORE_HOST_NODE_ID for n in mesh_resp.json()["nodes"])

    ping_resp = await client.post(
        f"/api/nodes/mesh/{CORE_HOST_NODE_ID}/dispatch",
        json={"action": "ping"},
    )
    assert ping_resp.status_code == 200, ping_resp.text
    assert ping_resp.json()["status"] == "completed"

    bad_action = await client.post(
        f"/api/nodes/mesh/{CORE_HOST_NODE_ID}/dispatch",
        json={"action": "shell_exec"},
    )
    assert bad_action.status_code == 400

    # Real FastAPI ASGI check: CoachPhoneOperator gets 403 on both mesh routes
    phone_app = FastAPI()

    @phone_app.middleware("http")
    async def inject_phone_op(request, call_next):
        request.state.operator = MagicMock(spec=CoachPhoneOperator)
        return await call_next(request)

    phone_app.include_router(nodes_api.router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=phone_app), base_url="https://test") as phone_client:
        assert (await phone_client.get("/api/nodes/mesh")).status_code == 403
        assert (
            await phone_client.post(f"/api/nodes/mesh/{CORE_HOST_NODE_ID}/dispatch", json={"action": "ping"})
        ).status_code == 403

    # Tool fails closed without authenticated operator context
    with pytest.raises(PermissionError):
        device_mesh_list()

    now = fake_clock.now(timezone.utc)
    async with get_session() as sess:
        sess.add(OperatorIdentity(id="id-tool-live"))
        sess.add(OperatorIdentity(id="id-tool-revoked", revoked_at=now))
        sess.add(
            OperatorSession(
                id="op-sess-live",
                token_hash="tok-hash-live",
                principal_id="op:tool-alice",
                operator_identity_id="id-tool-live",
                idle_expires_at=now + timedelta(hours=1),
                absolute_expires_at=now + timedelta(hours=2),
                is_bearer_tombstone=False,
            )
        )
        sess.add(
            OperatorSession(
                id="op-sess-revoked-ident",
                token_hash="tok-hash-ri",
                principal_id="op:tool-ri",
                operator_identity_id="id-tool-revoked",
                idle_expires_at=now + timedelta(hours=1),
                absolute_expires_at=now + timedelta(hours=2),
                is_bearer_tombstone=False,
            )
        )
        sess.add(
            OperatorSession(
                id="op-sess-expired",
                token_hash="tok-hash-exp",
                principal_id="op:tool-exp",
                operator_identity_id="id-tool-live",
                idle_expires_at=now - timedelta(minutes=1),
                absolute_expires_at=now + timedelta(hours=1),
                is_bearer_tombstone=False,
            )
        )
        await sess.commit()

    def _run_tool_as(principal_id: str, op_sess_id: str, conv_sess_id: str = "conv-1"):
        principal = TrustPrincipal(
            principal_id=principal_id,
            principal_type=PrincipalType.OPERATOR,
            authenticated=True,
            revoked=False,
            session_id="conv-1",
            operator_session_id=op_sess_id,
            grants=frozenset({AuthorityGrant.CAPABILITY_EXECUTE}),
        )
        tokens = set_runtime_context(session_id=conv_sess_id, approval_mode="high_risk", trust_principal=principal)
        try:
            return device_mesh_list()
        finally:
            reset_runtime_context(tokens)

    # Invalid local root marker -> refused
    monkeypatch.setattr("src.tools.mesh_tools.local_root_marker_valid", lambda _h: False)
    with pytest.raises(PermissionError):
        _run_tool_as("op:tool-alice", "op-sess-live")

    monkeypatch.setattr("src.tools.mesh_tools.local_root_marker_valid", lambda _h: True)
    # Mismatched conversation session -> refused
    with pytest.raises(PermissionError):
        _run_tool_as("op:tool-alice", "op-sess-live", conv_sess_id="conv-wrong")
    # Revoked OperatorIdentity -> refused
    with pytest.raises(PermissionError):
        _run_tool_as("op:tool-ri", "op-sess-revoked-ident")
    # Expired OperatorSession -> refused
    with pytest.raises(PermissionError):
        _run_tool_as("op:tool-exp", "op-sess-expired")

    # Live valid session + identity -> succeeds
    out = json.loads(_run_tool_as("op:tool-alice", "op-sess-live"))
    assert out["total_count"] >= 1
    assert any(n["node_id"] == CORE_HOST_NODE_ID for n in out["nodes"])

"""Slice 4 (#1763) tests: Relay-backed Edge MCP dispatch, write-ahead in_doubt ledger,
target_node_id fail-closed pinning, POST /api/nodes/mesh/{node_id}/probe, and governed node_invoke.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from config.settings import settings
from src.api.approvals import router as approvals_router
from src.api.catalog import install_catalog_item_by_name
from src.api.nodes import router as nodes_router
from src.approval.repository import approval_repository
from src.auth.middleware import OperatorAuthMiddleware
from src.auth.service import AuthenticatedOperator, create_session
from src.extensions.paired_edge import (
    DEFAULT_NODE_EXTENSION_ID,
    DEFAULT_NODE_REFERENCE,
    create_device_pairing,
)
from src.extensions.state import (
    load_extension_state_payload,
    save_extension_state_payload,
    set_node_adapter_device_pairing_entry,
)
from src.nodes.desktop_rpc_relay import (
    MAX_RPC_ARGS_BYTES,
    NodeRpcLedgerStatus,
    NodeRpcMethod,
    bind_desktop_rpc_owner,
    desktop_rpc_relay,
    get_node_rpc_ledger_entry,
    list_in_doubt_node_rpc_calls,
    reset_desktop_rpc_relay,
)
from src.nodes.mesh import (
    CORE_HOST_NODE_ID,
    MeshDispatchAction,
    MeshDispatchStatus,
    MeshError,
    dispatch_to_mesh_node,
)
from src.tools.mesh_tools import node_invoke, node_invoke_async
from src.tools.plugins_config import (
    McpLocation,
    McpServerYamlEntry,
    McpTransport,
    SeraphPluginsConfig,
    redact_plugins_config,
)
from src.utils.clock import get_clock
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")

ORIGIN = "http://127.0.0.1:3001"
HOST = "127.0.0.1:8004"


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(OperatorAuthMiddleware)
    app.include_router(approvals_router, prefix="/api")
    app.include_router(nodes_router, prefix="/api")
    return app


async def _seed_operator() -> tuple[AuthenticatedOperator, str]:
    token, operator = await create_session()
    return operator, token


async def _pair_desktop_node(
    *,
    owner_principal_id: str,
    device_id: str,
    pairing_id: str,
    label: str = "Work Mac",
    advertised_mcp_servers: list[str] | None = None,
    last_seen_delta: timedelta = timedelta(seconds=5),
) -> tuple[str, dict[str, str]]:
    install_result = install_catalog_item_by_name(DEFAULT_NODE_EXTENSION_ID)
    assert install_result.get("ok") or install_result.get("status") == "already_installed"
    payload = load_extension_state_payload()
    entry, credential, _revision = await create_device_pairing(
        payload,
        extension_id=DEFAULT_NODE_EXTENSION_ID,
        reference=DEFAULT_NODE_REFERENCE,
        name="openclaw-device",
        device_id=device_id,
        pairing_id=pairing_id,
        owner_principal_id=owner_principal_id,
        label=label,
        capability_scope="media.ingest",
        data_purpose="screen_capture",
        expected_revision=int(payload.get("revision") or 0),
    )
    now = get_clock().now(timezone.utc)
    entry["last_seen_at"] = (now - last_seen_delta).isoformat()
    entry["platform"] = "macos"
    entry["advertised_mcp_servers"] = list(advertised_mcp_servers or [])
    set_node_adapter_device_pairing_entry(
        payload,
        extension_id=DEFAULT_NODE_EXTENSION_ID,
        reference=DEFAULT_NODE_REFERENCE,
        name="openclaw-device",
        device_id=device_id,
        pairing=entry,
    )
    save_extension_state_payload(payload, expected_revision=int(payload.get("revision") or 0))
    headers = {
        "host": HOST,
        "authorization": f"Bearer {credential}",
        "x-seraph-node-device": device_id,
        "x-seraph-node-pairing": pairing_id,
        "x-seraph-node-extension": DEFAULT_NODE_EXTENSION_ID,
        "x-seraph-node-reference": DEFAULT_NODE_REFERENCE,
        "x-seraph-daemon-id": f"native-daemon:{device_id}",
    }
    return credential, headers


async def _wait_until_polled(
    client: httpx.AsyncClient,
    edge_headers: dict[str, str],
    *,
    max_yields: int = 200,
) -> dict:
    for _ in range(max_yields):
        resp = await client.get(
            "/api/nodes/edge/desktop-rpc/poll",
            params={"wait_seconds": 0},
            headers=edge_headers,
        )
        if resp.status_code == 200:
            return resp.json()
        assert resp.status_code == 204, f"unexpected poll status {resp.status_code}: {resp.text}"
        await asyncio.sleep(0)
    raise AssertionError("RPC request never appeared on poll endpoint")


def test_plugins_config_target_node_id_validation_and_redaction() -> None:
    cfg = SeraphPluginsConfig(
        mcp_servers={
            "apple-edge": McpServerYamlEntry(
                enabled=True,
                transport=McpTransport.STDIO,
                location=McpLocation.EDGE,
                target_node_id="  mac-work-1  ",
                command="uvx",
            ),
            "core-srv": McpServerYamlEntry(
                enabled=True,
                transport=McpTransport.STREAMABLE_HTTP,
                location=McpLocation.CORE,
                url="https://api.example.com/mcp",
            ),
        }
    )
    assert cfg.mcp_servers["apple-edge"].target_node_id == "mac-work-1"
    assert cfg.mcp_servers["core-srv"].target_node_id is None
    redacted = redact_plugins_config(cfg)
    assert redacted["mcp_servers"]["apple-edge"]["target_node_id"] == "mac-work-1"
    assert redacted["mcp_servers"]["core-srv"]["target_node_id"] is None

    with pytest.raises(ValueError, match="target_node_id"):
        McpServerYamlEntry(
            transport=McpTransport.STDIO,
            location=McpLocation.EDGE,
            target_node_id="../evil",
            command="uvx",
        )


@pytest.mark.asyncio
async def test_relay_rejects_disallowed_method_and_oversized_args(
    fake_clock,
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    reset_desktop_rpc_relay()
    fake_node = SimpleNamespace(node_id="mac-1")

    with bind_desktop_rpc_owner("op:alice"):
        with pytest.raises(MeshError) as exc:
            await desktop_rpc_relay.call(fake_node, "shell.exec", {})
        assert exc.value.status_code == 403
        assert exc.value.code == "node_rpc_method_forbidden"

        with pytest.raises(MeshError) as exc:
            await desktop_rpc_relay.call(
                fake_node,
                NodeRpcMethod.EDGE_MCP_CALL_TOOL.value,
                {"server": "apple-edge", "tool": "x", "arguments": {"big": "a" * (MAX_RPC_ARGS_BYTES + 1)}},
            )
        assert exc.value.status_code == 413
        assert exc.value.code == "node_dispatch_payload_too_large"


@pytest.mark.asyncio
async def test_write_ahead_in_doubt_ledger_survives_core_restart(
    fake_clock,
    monkeypatch,
    tmp_path: Path,
) -> None:
    ws_dir = tmp_path / "ws"
    monkeypatch.setattr(settings, "workspace_dir", str(ws_dir))
    reset_desktop_rpc_relay()
    fake_node = SimpleNamespace(node_id="mac-1")

    # Start an edge.mcp_call_tool RPC and deliver it to the daemon.
    async def _start_call() -> dict:
        with bind_desktop_rpc_owner("op:alice"):
            return await desktop_rpc_relay.call(
                fake_node,
                NodeRpcMethod.EDGE_MCP_CALL_TOOL.value,
                {
                    "server": "apple-edge",
                    "tool": "create_reminder",
                    "arguments": {"title": "Buy milk"},
                    "idempotency_key": "rem-42",
                },
            )

    call_task = asyncio.create_task(_start_call())
    polled = None
    for _ in range(50):
        polled = await desktop_rpc_relay.poll(owner_principal_id="op:alice", node_id="mac-1", wait_seconds=0)
        if polled is not None:
            break
        await asyncio.sleep(0)
    assert polled is not None
    req_id = polled["request_id"]

    # Ledger file MUST live under canonical artifacts/node-rpc-ledger/.
    ledger_path = ws_dir / "artifacts" / "node-rpc-ledger" / f"{req_id}.json"
    assert ledger_path.is_file()
    entry = get_node_rpc_ledger_entry(req_id)
    assert entry is not None
    assert entry["status"] == NodeRpcLedgerStatus.IN_DOUBT.value
    assert entry["server_name"] == "apple-edge"
    assert entry["tool_name"] == "create_reminder"
    assert "Buy milk" not in ledger_path.read_text(encoding="utf-8")

    # Simulate Core restart (in-memory relay reset while request was in-flight/delivered).
    reset_desktop_rpc_relay()
    with pytest.raises(asyncio.CancelledError):
        await call_task

    # After restart, persisted ledger surfaces the call as in_doubt and refuses silent replay.
    in_doubt = list_in_doubt_node_rpc_calls(owner_principal_id="op:alice", node_id="mac-1")
    assert len(in_doubt) == 1
    assert in_doubt[0]["request_id"] == req_id
    assert list_in_doubt_node_rpc_calls(owner_principal_id="op:bob", node_id="mac-1") == []

    with bind_desktop_rpc_owner("op:alice"):
        with pytest.raises(MeshError) as exc:
            await desktop_rpc_relay.call(
                fake_node,
                NodeRpcMethod.EDGE_MCP_CALL_TOOL.value,
                {
                    "server": "apple-edge",
                    "tool": "create_reminder",
                    "arguments": {"title": "Buy milk"},
                    "idempotency_key": "rem-42",
                },
            )
        assert exc.value.status_code == 409
        assert exc.value.code == "node_rpc_in_doubt"


@pytest.mark.asyncio
async def test_probe_endpoint_core_and_edge_over_asgi(
    db,
    fake_clock,
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "operator_auth_secret", "slice4-test-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "127.0.0.1,localhost")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    reset_desktop_rpc_relay()

    operator, cookie_token = await _seed_operator()
    _cred, edge_headers = await _pair_desktop_node(
        owner_principal_id=operator.principal.principal_id,
        device_id="mac-probe-1",
        pairing_id="pair-probe-1",
        advertised_mcp_servers=["apple-edge"],
    )
    op_headers = {
        "host": HOST,
        "origin": ORIGIN,
        "cookie": f"{settings.operator_auth_cookie_name}={cookie_token}",
    }

    app = _build_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50124))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{HOST}") as client:
        # Unauthenticated probe fails closed.
        unauth = await client.post(f"/api/nodes/mesh/{CORE_HOST_NODE_ID}/probe", headers={"host": HOST})
        assert unauth.status_code in (401, 403)

        # Core host probe returns static readiness with Cache-Control: no-store.
        core_resp = await client.post(
            f"/api/nodes/mesh/{CORE_HOST_NODE_ID}/probe",
            headers=op_headers,
        )
        assert core_resp.status_code == 200, core_resp.text
        assert core_resp.headers.get("cache-control") == "no-store"
        core_body = core_resp.json()
        assert core_body["node_id"] == CORE_HOST_NODE_ID
        assert core_body["kind"] == "core_host"
        assert isinstance(core_body["typed_capabilities"], list)

        # Edge desktop daemon probe dispatches edge.probe_capabilities over relay.
        probe_task = asyncio.create_task(
            client.post("/api/nodes/mesh/mac-probe-1/probe", headers=op_headers)
        )
        polled = await _wait_until_polled(client, edge_headers)
        assert polled["method"] == NodeRpcMethod.EDGE_PROBE_CAPABILITIES.value

        submit = await client.post(
            f"/api/nodes/edge/desktop-rpc/{polled['request_id']}/result",
            json={
                "status": "ok",
                "result": {
                    "edge_mcp_servers": ["apple-edge"],
                    "bridge_reachable": True,
                    "advertised_capabilities": [
                        {
                            "id": "mcp:apple-edge",
                            "kind": "mcp_server",
                            "display_name": "apple-edge",
                            "state": "ready",
                            "tools": ["reminders_list"],
                        }
                    ],
                },
            },
            headers=edge_headers,
        )
        assert submit.status_code == 200, submit.text

        probe_resp = await probe_task
        assert probe_resp.status_code == 200, probe_resp.text
        assert probe_resp.headers.get("cache-control") == "no-store"
        probe_body = probe_resp.json()
        assert probe_body["node_id"] == "mac-probe-1"
        assert probe_body["bridge_reachable"] is True
        assert probe_body["edge_mcp_servers"] == ["apple-edge"]


@pytest.mark.asyncio
async def test_target_node_id_pinning_mismatch_and_multi_node_ambiguity_fail_closed(
    db,
    fake_clock,
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "operator_auth_secret", "slice4-test-secret")
    reset_desktop_rpc_relay()

    operator, _token = await _seed_operator()
    await _pair_desktop_node(
        owner_principal_id=operator.principal.principal_id,
        device_id="mac-one",
        pairing_id="pair-one",
        label="Mac One",
        advertised_mcp_servers=["apple-edge"],
    )
    await _pair_desktop_node(
        owner_principal_id=operator.principal.principal_id,
        device_id="mac-two",
        pairing_id="pair-two",
        label="Mac Two",
        advertised_mcp_servers=["apple-edge"],
    )

    monkeypatch.setattr("src.nodes.mesh.agent_tools_available", lambda: True)
    monkeypatch.setattr("src.nodes.mesh.get_current_mcp_policy_mode", lambda: "full")
    monkeypatch.setattr("src.nodes.mesh.mcp_manager.tool_always_asks", lambda _s, _t: False)
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._status",
        {"apple-edge": {"status": "connected", "location": "edge", "target_node_id": None}},
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._config",
        {"apple-edge": {"enabled": True, "source": "seraph_mcp_host", "location": "edge", "target_node_id": None}},
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager.get_server_tools",
        lambda name: [SimpleNamespace(name="reminders_list")] if name == "apple-edge" else [],
    )

    # Ambiguous: two online desktop nodes host apple-edge without target_node_id pin -> 409.
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(
            operator,
            "mac-one",
            action=MeshDispatchAction.MCP_TOOL,
            server_name="apple-edge",
            tool_name="reminders_list",
            confirmed=True,
        )
    assert exc.value.status_code == 409
    assert exc.value.code == "node_target_ambiguous"

    # Pin apple-edge strictly to mac-two.
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._status",
        {"apple-edge": {"status": "connected", "location": "edge", "target_node_id": "mac-two"}},
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._config",
        {"apple-edge": {"enabled": True, "source": "seraph_mcp_host", "location": "edge", "target_node_id": "mac-two"}},
    )

    # Targeting mac-one now fails closed with node_target_mismatch (403).
    with pytest.raises(MeshError) as exc:
        await dispatch_to_mesh_node(
            operator,
            "mac-one",
            action=MeshDispatchAction.MCP_TOOL,
            server_name="apple-edge",
            tool_name="reminders_list",
            confirmed=True,
        )
    assert exc.value.status_code == 403
    assert exc.value.code == "node_target_mismatch"

    # Targeting mac-two succeeds via relay.
    async def _fake_relay(node, method, params):
        assert node.node_id == "mac-two"
        assert method == NodeRpcMethod.EDGE_MCP_CALL_TOOL.value
        assert params["server"] == "apple-edge"
        assert params["tool"] == "reminders_list"
        return {"status": "ok", "result": {"items": ["a", "b"]}}

    ok_res = await dispatch_to_mesh_node(
        operator,
        "mac-two",
        action=MeshDispatchAction.MCP_TOOL,
        server_name="apple-edge",
        tool_name="reminders_list",
        confirmed=True,
        rpc_caller=_fake_relay,
    )
    assert ok_res.status is MeshDispatchStatus.COMPLETED
    assert json.loads(ok_res.output or "{}") == {"items": ["a", "b"]}


@pytest.mark.asyncio
async def test_governed_node_invoke_approval_flow_and_fail_closed_checks(
    db,
    fake_clock,
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "operator_auth_secret", "slice4-test-secret")
    reset_desktop_rpc_relay()

    alice, _alice_token = await _seed_operator()
    bob, _bob_token = await _seed_operator()
    await _pair_desktop_node(
        owner_principal_id=alice.principal.principal_id,
        device_id="mac-alice-gov",
        pairing_id="pair-alice-gov",
        label="Alice Mac",
        advertised_mcp_servers=["apple-edge"],
    )

    monkeypatch.setattr("src.tools.mesh_tools.agent_tools_available", lambda: True)
    monkeypatch.setattr("src.nodes.mesh.agent_tools_available", lambda: True)
    monkeypatch.setattr("src.tools.mesh_tools.get_current_mcp_policy_mode", lambda: "approval")
    monkeypatch.setattr("src.nodes.mesh.get_current_mcp_policy_mode", lambda: "approval")
    monkeypatch.setattr("src.tools.mesh_tools.mcp_manager.tool_always_asks", lambda _s, _t: False)
    monkeypatch.setattr("src.nodes.mesh.mcp_manager.tool_always_asks", lambda _s, _t: False)
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._status",
        {"apple-edge": {"status": "connected", "location": "edge", "target_node_id": "mac-alice-gov"}},
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._config",
        {"apple-edge": {"enabled": True, "source": "seraph_mcp_host", "location": "edge", "target_node_id": "mac-alice-gov"}},
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager.get_server_tools",
        lambda name: [SimpleNamespace(name="reminders_list")] if name == "apple-edge" else [],
    )

    # Foreign-owned node fails closed with node_not_found.
    foreign = json.loads(
        await node_invoke_async(
            operator=bob,
            conversation_session_id="conv-bob",
            node_id="mac-alice-gov",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments="{}",
        )
    )
    assert foreign["status"] == "refused"
    assert foreign["reason_code"] == "node_not_found"

    # In approval policy mode, returns structured approval_required with exact digest (NOT HTTP 403 dead-end).
    pending_resp = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-alice",
            node_id="mac-alice-gov",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments='{"limit": 2}',
        )
    )
    assert pending_resp["status"] == "approval_required"
    assert pending_resp["approval_id"]
    assert pending_resp["payload_digest"]
    assert pending_resp["node_id"] == "mac-alice-gov"
    assert pending_resp["server_name"] == "apple-edge"

    # Approve the exact request with its exact payload digest and re-invoke with approval_id.
    await approval_repository.resolve(
        pending_resp["approval_id"],
        "approved",
        expected_payload_digest=pending_resp["payload_digest"],
    )

    # Tampered arguments fail closed against the exact digest!
    tampered = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-alice",
            node_id="mac-alice-gov",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments='{"limit": 999}',
            approval_id=pending_resp["approval_id"],
        )
    )
    assert tampered["status"] == "refused"
    assert tampered["reason_code"] == "approval_invalid_or_not_approved"

    # Exact matching arguments consume the approval once and dispatch over relay.
    async def _daemon_responder() -> None:
        for _ in range(100):
            polled = await desktop_rpc_relay.poll(
                owner_principal_id=alice.principal.principal_id,
                node_id="mac-alice-gov",
                wait_seconds=0,
            )
            if polled is not None:
                desktop_rpc_relay.submit_result(
                    owner_principal_id=alice.principal.principal_id,
                    node_id="mac-alice-gov",
                    request_id=polled["request_id"],
                    response={"status": "ok", "result": {"ok": True, "count": 2}},
                )
                return
            await asyncio.sleep(0)
        raise AssertionError("relay never received node_invoke call")

    responder_task = asyncio.create_task(_daemon_responder())
    executed = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-alice",
            node_id="mac-alice-gov",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments='{"limit": 2}',
            approval_id=pending_resp["approval_id"],
        )
    )
    await responder_task
    assert executed["status"] == "completed"
    assert executed["server_name"] == "apple-edge"
    assert json.loads(executed["output"]) == {"ok": True, "count": 2}

    # Replay with already-consumed approval_id fails closed.
    replay = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-alice",
            node_id="mac-alice-gov",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments='{"limit": 2}',
            approval_id=pending_resp["approval_id"],
        )
    )
    assert replay["status"] == "refused"
    assert replay["reason_code"] == "approval_invalid_or_not_approved"

    # Offline node fails closed.
    fake_clock.advance(600)
    offline = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-alice",
            node_id="mac-alice-gov",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments="{}",
        )
    )
    assert offline["status"] == "refused"
    assert offline["reason_code"] == "node_offline"

    # Sync tool wrapper requires authenticated operator context.
    with pytest.raises(PermissionError):
        node_invoke(node_id="mac-alice-gov", server_name="apple-edge", tool_name="reminders_list")


@pytest.mark.asyncio
async def test_node_invoke_full_mode_cannot_bypass_exact_digest_approval_via_http(
    db,
    fake_clock,
    monkeypatch,
    tmp_path: Path,
) -> None:
    """In default policy_mode='full', LLM confirmed=True MUST NOT bypass exact-digest approval
    on edge/seraph_mcp_host servers, and POST /api/approvals/{id}/approve MUST reject blind approval.
    """
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "operator_auth_secret", "slice4-exact-approval-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "127.0.0.1,localhost")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    reset_desktop_rpc_relay()

    alice, cookie_token = await _seed_operator()
    await _pair_desktop_node(
        owner_principal_id=alice.principal.principal_id,
        device_id="mac-full-1",
        pairing_id="pair-full-1",
        label="Alice Mac",
        advertised_mcp_servers=["apple-edge"],
    )
    monkeypatch.setattr("src.tools.mesh_tools.agent_tools_available", lambda: True)
    monkeypatch.setattr("src.nodes.mesh.agent_tools_available", lambda: True)
    monkeypatch.setattr("src.tools.mesh_tools.get_current_mcp_policy_mode", lambda: "full")
    monkeypatch.setattr("src.nodes.mesh.get_current_mcp_policy_mode", lambda: "full")
    # Do NOT mock tool_always_asks — real fail-closed behavior for edge / seraph_mcp_host!
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._status",
        {"apple-edge": {"status": "connected", "location": "edge", "target_node_id": "mac-full-1"}},
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._config",
        {"apple-edge": {"enabled": True, "source": "seraph_mcp_host", "location": "edge", "target_node_id": "mac-full-1"}},
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager.get_server_tools",
        lambda name: [SimpleNamespace(name="reminders_list")] if name == "apple-edge" else [],
    )

    # Sensitive args fail closed BEFORE creating any approval row.
    sensitive_refused = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-full",
            node_id="mac-full-1",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments='{"api_key": "sk-secret-1234567890123456"}',
            confirmed=True,
        )
    )
    assert sensitive_refused["status"] == "refused"
    assert sensitive_refused["reason_code"] == "node_dispatch_sensitive_args_forbidden"

    # LLM passing confirmed=True in policy_mode='full' MUST still return approval_required!
    pending = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-full",
            node_id="mac-full-1",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments='{"limit": 1}',
            confirmed=True,
        )
    )
    assert pending["status"] == "approval_required"
    approval_id = pending["approval_id"]
    payload_digest = pending["payload_digest"]

    op_headers = {
        "host": HOST,
        "origin": ORIGIN,
        "cookie": f"{settings.operator_auth_cookie_name}={cookie_token}",
    }
    app = _build_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50125))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{HOST}") as client:
        # Blind approval without payload_digest MUST fail closed!
        blind = await client.post(
            f"/api/approvals/{approval_id}/approve",
            json={},
            headers=op_headers,
        )
        assert blind.status_code in (400, 409, 422), blind.text

        # Wrong payload_digest MUST fail closed!
        wrong = await client.post(
            f"/api/approvals/{approval_id}/approve",
            json={"payload_digest": "0" * 64},
            headers=op_headers,
        )
        assert wrong.status_code in (400, 409), wrong.text

        # Exact payload_digest succeeds!
        ok = await client.post(
            f"/api/approvals/{approval_id}/approve",
            json={"payload_digest": payload_digest},
            headers=op_headers,
        )
        assert ok.status_code == 200, ok.text

    # Wrong conversation_session_id fails closed against the approved row!
    wrong_conv = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-other",
            node_id="mac-full-1",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments='{"limit": 1}',
            approval_id=approval_id,
        )
    )
    assert wrong_conv["status"] == "refused"
    assert wrong_conv["reason_code"] == "approval_invalid_or_not_approved"

    # Matching conversation_session_id consumes the approval and dispatches via relay.
    async def _responder() -> None:
        for _ in range(100):
            polled = await desktop_rpc_relay.poll(
                owner_principal_id=alice.principal.principal_id,
                node_id="mac-full-1",
                wait_seconds=0,
            )
            if polled is not None:
                desktop_rpc_relay.submit_result(
                    owner_principal_id=alice.principal.principal_id,
                    node_id="mac-full-1",
                    request_id=polled["request_id"],
                    response={"status": "ok", "result": {"ok": True}},
                )
                return
            await asyncio.sleep(0)
        raise AssertionError("relay never received call")

    responder = asyncio.create_task(_responder())
    executed = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-full",
            node_id="mac-full-1",
            server_name="apple-edge",
            tool_name="reminders_list",
            arguments='{"limit": 1}',
            approval_id=approval_id,
        )
    )
    await responder
    assert executed["status"] == "completed"

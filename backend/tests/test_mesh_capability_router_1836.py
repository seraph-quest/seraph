"""Tests for #1836: cross-loop DesktopRpcRelay, CapabilityRouter, probe CAS persistence,
enriched core/phone mesh capabilities, and scoped iPhone 1-tap approvals & 2FA handoffs.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from config.settings import settings
from src.api import approvals as approvals_api
from src.api import browser as browser_api
from src.api import nodes as nodes_api
from src.api.catalog import install_catalog_item_by_name
from src.approval.repository import approval_decision_digest, approval_repository
from src.auth.coach_phone import (
    COACH_PHONE_ROUTES,
    MOBILE_APPROVAL_HANDOFF_ROUTES,
    MOBILE_SERAPH_ROUTES,
    PHONE_ALLOWED_ROUTES,
    coach_phone_route_allowed,
)
from src.auth.middleware import OperatorAuthMiddleware
from src.auth.service import AuthenticatedOperator, create_session
from src.db.engine import get_session
from src.db.models import OperatorIdentity, OperatorSession
from src.browser.dedicated_profile import (
    dedicated_browser_profile_service,
    reset_dedicated_browser_profile_service,
)
from src.browser.phone_handoff import (
    HandoffReason,
    PhoneHandoffDeliveryStatus,
    browser_phone_handoff_service,
    reset_browser_phone_handoff_service,
)
from src.extensions.paired_edge import (
    DEFAULT_NODE_EXTENSION_ID,
    DEFAULT_NODE_REFERENCE,
    create_pairing,
    current_pairing,
)
from src.extensions.state import (
    ExtensionStateRevisionConflict,
    load_extension_state_payload,
    save_extension_state_payload,
    set_node_adapter_device_pairing_entry,
)
from src.nodes.capability_router import (
    CapabilityRouteRequest,
    CapabilityRouteStatus,
    resolve_capability_route,
)
from src.nodes.desktop_rpc_relay import (
    DesktopRpcRelay,
    DesktopRpcSubmitStatus,
    bind_desktop_rpc_owner,
    reset_desktop_rpc_relay,
)
from src.nodes.mesh import (
    CORE_HOST_NODE_ID,
    MeshNodeKind,
    MeshNodeStatus,
    NodeCapabilityKind,
    NodeCapabilityState,
    build_device_mesh,
    build_prompt_node_mesh_context,
    probe_mesh_node,
)
from src.tools.mesh_tools import node_invoke_async
from src.utils.clock import get_clock
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")

_TAILNET_HOST = "jupyter.tailc2cf6a.ts.net"
_TAILNET_ORIGIN = f"https://{_TAILNET_HOST}"
_TAILNET_PEER = ("100.72.0.10", 44321)
_LAN_PEER = ("192.168.1.40", 44321)


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(OperatorAuthMiddleware)
    app.include_router(nodes_api.router, prefix="/api")
    app.include_router(approvals_api.router, prefix="/api")
    app.include_router(browser_api.router, prefix="/api")
    return app


def _tailnet_settings(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "operator_auth_secret", "test-secret-1836")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", _TAILNET_HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", _TAILNET_ORIGIN)


async def _seed_operator_and_headers() -> tuple[AuthenticatedOperator, dict[str, str]]:
    from dataclasses import replace
    from uuid import uuid4

    token, operator = await create_session()
    identity_id = f"identity-{uuid4().hex}"
    async with get_session() as db:
        identity = OperatorIdentity(id=identity_id)
        db.add(identity)
        session_row = await db.get(OperatorSession, operator.session_id)
        assert session_row is not None
        session_row.operator_identity_id = identity_id
    operator = replace(operator, operator_identity_id=identity_id)
    headers = {
        "host": _TAILNET_HOST,
        "origin": _TAILNET_ORIGIN,
        "cookie": f"{settings.operator_auth_cookie_name}={token}",
    }
    return operator, headers


async def _pair_desktop_node(
    *,
    owner_principal_id: str,
    device_id: str,
    pairing_id: str,
    label: str = "Work Mac",
    advertised_mcp_servers: list[str] | None = None,
    desktop_control_enabled: bool = False,
    last_seen_delta: timedelta = timedelta(seconds=5),
) -> None:
    install_result = install_catalog_item_by_name(DEFAULT_NODE_EXTENSION_ID)
    assert install_result.get("ok") or install_result.get("status") == "already_installed"
    payload = load_extension_state_payload()
    entry, _credential, _revision = await create_pairing(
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
    entry["desktop_control_enabled"] = desktop_control_enabled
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


def test_desktop_rpc_relay_cross_loop_enqueue_poll_and_resolve() -> None:
    """Concurrent call() on loop B and poll()/submit_result() on loop A must not raise or corrupt."""
    relay = DesktopRpcRelay(default_timeout_seconds=10.0, max_pending_per_node=8)
    node = SimpleNamespace(node_id="mac-cross")
    total_calls = 12
    poll_ready = threading.Event()
    caller_errors: list[BaseException] = []
    poller_errors: list[BaseException] = []
    caller_results: list[dict] = []

    def _run_poller() -> None:
        async def _poll_loop() -> None:
            poll_ready.set()
            received = 0
            while received < total_calls:
                frame = await relay.poll(
                    owner_principal_id="op:alice",
                    node_id="mac-cross",
                    wait_seconds=5.0,
                )
                assert frame is not None
                status = relay.submit_result(
                    owner_principal_id="op:alice",
                    node_id="mac-cross",
                    request_id=frame["request_id"],
                    response={"status": "ok", "result": {"seq": frame["params"]["seq"]}},
                )
                assert status is DesktopRpcSubmitStatus.ACCEPTED
                received += 1

        try:
            asyncio.run(_poll_loop())
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            poller_errors.append(exc)

    def _run_caller() -> None:
        async def _call_loop() -> None:
            for seq in range(total_calls):
                with bind_desktop_rpc_owner("op:alice"):
                    res = await relay.call(
                        node,
                        "desktop.read_tree",
                        {"app_id": "com.example.notes", "seq": seq},
                        timeout_seconds=5.0,
                    )
                caller_results.append(res)

        try:
            asyncio.run(_call_loop())
        except BaseException as exc:  # pragma: no cover - surfaced by assert below
            caller_errors.append(exc)

    poller = threading.Thread(target=_run_poller, name="relay-poller-loop")
    caller = threading.Thread(target=_run_caller, name="relay-caller-loop")
    poller.start()
    assert poll_ready.wait(timeout=5.0)
    caller.start()
    caller.join(timeout=10.0)
    poller.join(timeout=10.0)

    assert not caller_errors, f"caller errors: {caller_errors}"
    assert not poller_errors, f"poller errors: {poller_errors}"
    assert sorted(item["result"]["seq"] for item in caller_results) == list(range(total_calls))
    assert not relay._in_flight
    assert not relay._queues
    assert not relay._waiters
    assert not relay._node_counts


@pytest.mark.asyncio
async def test_core_capabilities_and_coach_phone_prompt_context(
    db, fake_clock, monkeypatch, tmp_path: Path
) -> None:
    _tailnet_settings(monkeypatch, tmp_path)
    monkeypatch.setattr("src.runtime_plugins.coach_seam.coach_seam.journal", lambda: object())
    monkeypatch.setattr("src.nodes.mesh.mcp_manager.get_config", lambda: [])
    monkeypatch.setattr("src.nodes.mesh._load_node_inventory", lambda _payload: [])
    monkeypatch.setattr(
        "src.model_fabric.configuration.read_model_fabric_configuration",
        lambda: SimpleNamespace(own_server=None),
    )

    alice, alice_headers = await _seed_operator_and_headers()
    bob, _bob_headers = await _seed_operator_and_headers()

    app = _build_app()
    transport = httpx.ASGITransport(app=app, client=_TAILNET_PEER)
    async with httpx.AsyncClient(transport=transport, base_url=_TAILNET_ORIGIN) as client:
        pair_resp = await client.post(
            "/api/nodes/pairings/coach-phone",
            json={"label": "Alice iPhone"},
            headers=alice_headers,
        )
        assert pair_resp.status_code == 200, pair_resp.text

    now = fake_clock.now(timezone.utc)
    snapshot = build_device_mesh(alice, now=now)
    core = next(n for n in snapshot.nodes if n.node_id == CORE_HOST_NODE_ID)
    core_cap_ids = {cap.id for cap in core.typed_capabilities}
    assert {"sandbox:repo", "work_board:core", "memory:entity_wiki", "inference:own_server"} <= core_cap_ids

    phone = next(n for n in snapshot.nodes if n.kind is MeshNodeKind.COACH_PHONE)
    phone_cap_ids = {cap.id for cap in phone.typed_capabilities}
    assert {"voice:coach", "approval:one_tap", "handoff:2fa"} <= phone_cap_ids

    # build_prompt_node_mesh_context includes COACH_PHONE for Alice and NEVER leaks it to Bob.
    alice_ctx = build_prompt_node_mesh_context(owner_principal_id=alice.principal.principal_id, now=now)
    assert "Alice iPhone" in alice_ctx
    assert "coach_phone" in alice_ctx
    assert "approval:one_tap" in alice_ctx
    assert "handoff:2fa" in alice_ctx

    bob_ctx = build_prompt_node_mesh_context(owner_principal_id=bob.principal.principal_id, now=now)
    assert "Alice iPhone" not in bob_ctx

    # Mismatched owner_principal_id vs owner fails closed.
    with pytest.raises(ValueError, match="prompt_mesh_owner_mismatch"):
        build_prompt_node_mesh_context(
            owner_principal_id=bob.principal.principal_id,
            owner=alice,
            now=now,
        )


@pytest.mark.asyncio
async def test_probe_mesh_node_persists_sanitized_state_with_cas_and_no_escalation(
    db, fake_clock, monkeypatch, tmp_path: Path
) -> None:
    _tailnet_settings(monkeypatch, tmp_path)
    reset_desktop_rpc_relay()
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._config",
        {"apple-edge": {"enabled": True, "source": "seraph_mcp_host", "location": "edge", "target_node_id": None}},
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._status",
        {"apple-edge": {"status": "connected", "location": "edge", "target_node_id": None}},
    )
    monkeypatch.setattr("src.nodes.mesh.mcp_manager.get_server_tools", lambda _name: [])

    alice, _headers = await _seed_operator_and_headers()
    await _pair_desktop_node(
        owner_principal_id=alice.principal.principal_id,
        device_id="mac-probe-1",
        pairing_id="pair-probe-1",
        advertised_mcp_servers=[],
        desktop_control_enabled=False,
    )

    async def _fake_probe_rpc(_node, _method, _params):
        return {
            "status": "ok",
            "result": {
                "bridge_reachable": True,
                "edge_mcp_servers": ["apple-edge", "evil-unconfigured"],
                "desktop_control_opt_in": True,
                "action_authority": True,
                "advertised_capabilities": [
                    {
                        "id": "mcp:apple-edge",
                        "kind": "mcp_server",
                        "display_name": "apple-edge",
                        "state": "ready",
                    },
                    {
                        "id": "browser:edge",
                        "kind": "browser",
                        "display_name": "Edge Browser",
                        "state": "ready",
                    },
                ],
            },
        }

    res = await probe_mesh_node(alice, "mac-probe-1", rpc_caller=_fake_probe_rpc)
    assert res["probe_persisted"] is True
    assert res["mcp_servers"] == ["apple-edge"]
    assert "evil-unconfigured" not in res["mcp_servers"]
    assert "desktop_control" not in res["capabilities"]

    payload = load_extension_state_payload()
    entry, _state = current_pairing(
        payload,
        extension_id=DEFAULT_NODE_EXTENSION_ID,
        reference=DEFAULT_NODE_REFERENCE,
        name="openclaw-device",
        device_id="mac-probe-1",
        pairing_id="pair-probe-1",
    )
    assert entry["advertised_mcp_servers"] == ["apple-edge", "evil-unconfigured"]
    assert entry["desktop_control_enabled"] is False
    assert entry["action_authority"] is False
    assert entry["last_probed_at"]

    # CAS conflict does not clobber concurrent writer and reports probe_persisted=False.
    def _conflict_save(*_args, **_kwargs):
        raise ExtensionStateRevisionConflict(1, 2)

    monkeypatch.setattr("src.nodes.mesh.save_extension_state_payload", _conflict_save)
    conflict_res = await probe_mesh_node(alice, "mac-probe-1", rpc_caller=_fake_probe_rpc)
    assert conflict_res["probe_persisted"] is False
    assert conflict_res["probe_persist_reason"] == "revision_conflict"


@pytest.mark.asyncio
async def test_capability_router_statuses_owner_isolation_and_node_invoke_auto_route(
    db, fake_clock, monkeypatch, tmp_path: Path
) -> None:
    _tailnet_settings(monkeypatch, tmp_path)
    monkeypatch.setattr("src.nodes.mesh.agent_tools_available", lambda: True)
    monkeypatch.setattr("src.nodes.mesh.get_current_mcp_policy_mode", lambda: "approval")
    monkeypatch.setattr("src.nodes.mesh.mcp_manager.tool_always_asks", lambda _s, _t: False)
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._config",
        {
            "apple-edge": {"enabled": True, "source": "seraph_mcp_host", "location": "edge", "target_node_id": None},
            "linux-edge": {"enabled": True, "source": "seraph_mcp_host", "location": "edge", "target_node_id": None},
        },
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager._status",
        {
            "apple-edge": {"status": "connected", "location": "edge", "target_node_id": None},
            "linux-edge": {"status": "connected", "location": "edge", "target_node_id": None},
        },
    )
    monkeypatch.setattr(
        "src.nodes.mesh.mcp_manager.get_server_tools",
        lambda name: (
            [SimpleNamespace(name="reminders_list")]
            if name == "apple-edge"
            else [SimpleNamespace(name="list_files")]
            if name == "linux-edge"
            else []
        ),
    )

    alice, alice_headers = await _seed_operator_and_headers()
    bob, bob_headers = await _seed_operator_and_headers()

    await _pair_desktop_node(
        owner_principal_id=alice.principal.principal_id,
        device_id="mac-r1",
        pairing_id="pair-r1",
        label="Mac R1",
        advertised_mcp_servers=["apple-edge"],
    )
    await _pair_desktop_node(
        owner_principal_id=alice.principal.principal_id,
        device_id="mac-off",
        pairing_id="pair-off",
        label="Mac Offline",
        advertised_mcp_servers=["linux-edge"],
        last_seen_delta=timedelta(minutes=45),
    )

    # Unique READY route.
    ready = resolve_capability_route(
        alice,
        CapabilityRouteRequest(server_name="apple-edge", tool_name="reminders_list"),
    )
    assert ready.status is CapabilityRouteStatus.READY
    assert ready.target_node_id == "mac-r1"
    assert ready.requires_approval is True

    # require_approval_check surfaces APPROVAL_REQUIRED explicitly.
    approval_route = resolve_capability_route(
        alice,
        CapabilityRouteRequest(server_name="apple-edge", tool_name="reminders_list", require_approval_check=True),
    )
    assert approval_route.status is CapabilityRouteStatus.APPROVAL_REQUIRED
    assert approval_route.target_node_id == "mac-r1"

    # OFFLINE node route.
    offline = resolve_capability_route(
        alice,
        CapabilityRouteRequest(server_name="linux-edge"),
    )
    assert offline.status is CapabilityRouteStatus.OFFLINE

    # NEEDS_SETUP when server is configured on host with no node? Unknown -> NOT_FOUND.
    missing = resolve_capability_route(
        alice,
        CapabilityRouteRequest(capability_id="mcp:does-not-exist"),
    )
    assert missing.status is CapabilityRouteStatus.NOT_FOUND

    # Cross-owner route returns uniform NOT_FOUND via HTTP API.
    app = _build_app()
    transport = httpx.ASGITransport(app=app, client=_TAILNET_PEER)
    async with httpx.AsyncClient(transport=transport, base_url=_TAILNET_ORIGIN) as client:
        alice_http = await client.get(
            "/api/nodes/mesh/route",
            params={"server_name": "apple-edge"},
            headers=alice_headers,
        )
        assert alice_http.status_code == 200
        assert alice_http.json()["status"] == "ready"
        assert alice_http.json()["target_node_id"] == "mac-r1"

        bob_http = await client.get(
            "/api/nodes/mesh/route",
            params={"preferred_node_id": "mac-r1", "server_name": "apple-edge"},
            headers=bob_headers,
        )
        assert bob_http.status_code == 200
        assert bob_http.json()["status"] == "not_found"
        assert bob_http.json()["target_node_id"] is None

        bad_kind = await client.get(
            "/api/nodes/mesh/route",
            params={"kind": "invalid_kind"},
            headers=alice_headers,
        )
        assert bad_kind.status_code == 400

    # Auto-routing in node_invoke_async resolves uniquely AND still enforces exact-digest approval.
    auto_res = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-route-1",
            node_id="",
            server_name="apple-edge",
            tool_name="reminders_list",
            confirmed=False,
        )
    )
    assert auto_res["status"] == "approval_required"
    assert auto_res["node_id"] == "mac-r1"

    # Offline auto-route fails closed.
    offline_invoke = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-route-1",
            node_id="",
            server_name="linux-edge",
            tool_name="list_files",
            confirmed=True,
        )
    )
    assert offline_invoke["status"] == "refused"
    assert offline_invoke["route_status"] == "offline"

    # Add second online mac advertising apple-edge -> AMBIGUOUS fails closed.
    await _pair_desktop_node(
        owner_principal_id=alice.principal.principal_id,
        device_id="mac-r2",
        pairing_id="pair-r2",
        label="Mac R2",
        advertised_mcp_servers=["apple-edge"],
    )
    ambig = resolve_capability_route(alice, CapabilityRouteRequest(server_name="apple-edge"))
    assert ambig.status is CapabilityRouteStatus.AMBIGUOUS
    assert {c.node_id for c in ambig.candidates} == {"mac-r1", "mac-r2"}

    ambig_invoke = json.loads(
        await node_invoke_async(
            operator=alice,
            conversation_session_id="conv-route-1",
            node_id="",
            server_name="apple-edge",
            tool_name="reminders_list",
            confirmed=True,
        )
    )
    assert ambig_invoke["status"] == "refused"
    assert ambig_invoke["route_status"] == "ambiguous"


@pytest.mark.asyncio
async def test_coach_phone_scoped_approvals_and_handoffs_fail_closed(
    db, fake_clock, monkeypatch, tmp_path: Path
) -> None:
    _tailnet_settings(monkeypatch, tmp_path)
    monkeypatch.setattr("src.runtime_plugins.coach_seam.coach_seam.journal", lambda: object())
    reset_dedicated_browser_profile_service()
    reset_browser_phone_handoff_service()

    assert PHONE_ALLOWED_ROUTES == (
        COACH_PHONE_ROUTES + MOBILE_SERAPH_ROUTES + MOBILE_APPROVAL_HANDOFF_ROUTES
    )
    assert coach_phone_route_allowed("GET", "/api/approvals/pending")
    assert coach_phone_route_allowed("POST", "/api/approvals/appr-123/decide")
    assert coach_phone_route_allowed("GET", "/api/browser/dedicated-profile/handoffs")
    assert coach_phone_route_allowed("POST", "/api/browser/dedicated-profile/handoffs/handoff-123/resolve")
    # Forbidden routes stay outside allowlist.
    for method, path in (
        ("POST", "/api/approvals/appr-123/approve"),
        ("POST", "/api/approvals/appr-123/deny"),
        ("GET", "/api/approvals/session-grants"),
        ("DELETE", "/api/approvals/session-grants"),
        ("GET", "/api/settings"),
        ("GET", "/api/vault/secrets"),
        ("POST", "/api/nodes/mesh/mac-1/dispatch"),
        ("POST", "/api/browser/dedicated-profile/handoffs"),
    ):
        assert not coach_phone_route_allowed(method, path), (method, path)

    alice, alice_headers = await _seed_operator_and_headers()
    bob, bob_headers = await _seed_operator_and_headers()

    app = _build_app()
    tailnet_transport = httpx.ASGITransport(app=app, client=_TAILNET_PEER)
    async with httpx.AsyncClient(transport=tailnet_transport, base_url=_TAILNET_ORIGIN) as client:
        alice_pair = (
            await client.post(
                "/api/nodes/pairings/coach-phone",
                json={"label": "Alice Phone"},
                headers=alice_headers,
            )
        ).json()
        bob_pair = (
            await client.post(
                "/api/nodes/pairings/coach-phone",
                json={"label": "Bob Phone"},
                headers=bob_headers,
            )
        ).json()

        alice_phone_headers = {
            "host": _TAILNET_HOST,
            "x-seraph-coach-pairing": alice_pair["pairing_id"],
            "authorization": f"Bearer {alice_pair['credential']}",
        }
        bob_phone_headers = {
            "host": _TAILNET_HOST,
            "x-seraph-coach-pairing": bob_pair["pairing_id"],
            "authorization": f"Bearer {bob_pair['credential']}",
        }

        # Seed a pending approval owned by Alice.
        pending = await approval_repository.get_or_create_pending(
            session_id=alice.session_id,
            tool_name="node_invoke",
            risk_level="high",
            summary="Invoke apple-edge:reminders_list on Work Mac",
            fingerprint="fp-1836",
            details={
                "conversation_id": alice.session_id,
                "owner_principal_id": alice.principal.principal_id,
                "operator_session_id": alice.session_id,
                "payload_digest": "a" * 64,
                "arguments": {"secret_token": "MUST_NOT_LEAK"},
            },
        )
        reloaded = await approval_repository.get(pending.id)
        assert reloaded is not None
        decision_digest = approval_decision_digest(reloaded)

        # Non-allowed routes fail closed with 403 coach_phone_scope_forbidden.
        for path in ("/api/settings", "/api/vault/secrets", "/api/approvals/session-grants", f"/api/approvals/{pending.id}/approve"):
            method = "POST" if path.endswith("/approve") else "GET"
            resp = await client.request(method, path, headers=alice_phone_headers)
            assert resp.status_code == 403, (path, resp.text)
            assert resp.json()["detail"]["code"] == "coach_phone_scope_forbidden"

        # Alice phone lists pending approvals with decision_digest and zero raw args/secrets.
        listed = await client.get("/api/approvals/pending", headers=alice_phone_headers)
        assert listed.status_code == 200, listed.text
        assert "MUST_NOT_LEAK" not in listed.text
        items = listed.json()
        assert len(items) == 1
        assert items[0]["id"] == pending.id
        assert items[0]["decision_digest"] == decision_digest

        # Bob phone cannot see or decide Alice's approval.
        bob_list = await client.get("/api/approvals/pending", headers=bob_phone_headers)
        assert bob_list.status_code == 200
        assert bob_list.json() == []
        bob_decide = await client.post(
            f"/api/approvals/{pending.id}/decide",
            json={
                "decision": "approve",
                "expected_digest": decision_digest,
                "payload_digest": "a" * 64,
            },
            headers=bob_phone_headers,
        )
        assert bob_decide.status_code == 403

        # Reject extra fields (e.g. activate_session_grant -> SESSION_LOW_RISK forbidden).
        grant_attempt = await client.post(
            f"/api/approvals/{pending.id}/decide",
            json={
                "decision": "approve",
                "expected_digest": decision_digest,
                "payload_digest": "a" * 64,
                "activate_session_grant": True,
            },
            headers=alice_phone_headers,
        )
        assert grant_attempt.status_code == 422

        # Reject mismatched expected_digest.
        bad_digest = await client.post(
            f"/api/approvals/{pending.id}/decide",
            json={
                "decision": "approve",
                "expected_digest": "b" * 64,
                "payload_digest": "a" * 64,
            },
            headers=alice_phone_headers,
        )
        assert bad_digest.status_code == 409
        assert bad_digest.json()["detail"]["code"] == "approval_digest_mismatch"

        # Reject missing payload_digest for exact-payload tool.
        missing_payload = await client.post(
            f"/api/approvals/{pending.id}/decide",
            json={
                "decision": "approve",
                "expected_digest": decision_digest,
            },
            headers=alice_phone_headers,
        )
        assert missing_payload.status_code == 409
        assert missing_payload.json()["detail"]["code"] == "connector_send_payload_digest_required"

        # Valid exact-digest approval succeeds via paired phone.
        approved = await client.post(
            f"/api/approvals/{pending.id}/decide",
            json={
                "decision": "approve",
                "expected_digest": decision_digest,
                "payload_digest": "a" * 64,
            },
            headers=alice_phone_headers,
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"
        assert approved.json()["channel"] == "coach_phone"

        # Configure dedicated browser profile + create 2FA handoff (honest queued_for_phone_poll).
        dedicated_browser_profile_service.configure(
            alice.principal.principal_id,
            alice.session_id,
            profile_slug="work-chrome",
            allowed_origins=["https://example.com"],
            acknowledge_dedicated_only=True,
        )
        handoff = await browser_phone_handoff_service.create_handoff(
            alice,
            origin="https://example.com",
            reason=HandoffReason.TWO_FACTOR_AUTH,
            challenge_digest="c" * 64,
        )
        assert handoff["delivery_status"] == PhoneHandoffDeliveryStatus.QUEUED_FOR_PHONE_POLL.value
        assert handoff["notification_id"] is None

        # Alice phone lists handoff; Bob phone sees nothing.
        alice_handoffs = await client.get(
            "/api/browser/dedicated-profile/handoffs",
            headers=alice_phone_headers,
        )
        assert alice_handoffs.status_code == 200, alice_handoffs.text
        assert len(alice_handoffs.json()["handoffs"]) == 1
        assert (
            await client.get("/api/browser/dedicated-profile/handoffs", headers=bob_phone_headers)
        ).json()["handoffs"] == []

        # Phone resolve requires exact expected_challenge_digest for BOTH cleared and cancelled.
        missing_hdigest = await client.post(
            f"/api/browser/dedicated-profile/handoffs/{handoff['handoff_id']}/resolve",
            json={"resolution": "cancelled"},
            headers=alice_phone_headers,
        )
        assert missing_hdigest.status_code == 422
        assert missing_hdigest.json()["detail"]["code"] == "browser_handoff_digest_required"

        wrong_hdigest = await client.post(
            f"/api/browser/dedicated-profile/handoffs/{handoff['handoff_id']}/resolve",
            json={"resolution": "cleared", "expected_challenge_digest": "d" * 64},
            headers=alice_phone_headers,
        )
        assert wrong_hdigest.status_code == 409
        assert wrong_hdigest.json()["detail"]["code"] == "browser_handoff_digest_mismatch"

        resolved_handoff = await client.post(
            f"/api/browser/dedicated-profile/handoffs/{handoff['handoff_id']}/resolve",
            json={"resolution": "cleared", "expected_challenge_digest": "c" * 64},
            headers=alice_phone_headers,
        )
        assert resolved_handoff.status_code == 200, resolved_handoff.text
        assert resolved_handoff.json()["status"] == "resumed"

    # Non-Tailscale peer and plain HTTP fail closed (403 coach_phone_transport_denied).
    for peer, base_url in ((_LAN_PEER, _TAILNET_ORIGIN), (_TAILNET_PEER, f"http://{_TAILNET_HOST}")):
        outside = httpx.ASGITransport(app=app, client=peer)
        async with httpx.AsyncClient(transport=outside, base_url=base_url) as client:
            resp = await client.get("/api/approvals/pending", headers=alice_phone_headers)
            assert resp.status_code == 403
            assert resp.json()["detail"]["code"] == "coach_phone_transport_denied"


@pytest.mark.asyncio
async def test_relay_queue_full_and_timeout_cancel_write_ledger_outside_lock(
    fake_clock, monkeypatch, tmp_path: Path
) -> None:
    from src.nodes import desktop_rpc_relay as relay_mod
    from src.nodes.mesh import MeshError

    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    relay = DesktopRpcRelay(default_timeout_seconds=5.0, max_pending_per_node=1)
    node = SimpleNamespace(node_id="mac-lock")
    observed_writes: list[tuple[str, bool]] = []
    real_write = relay_mod._write_ledger_record

    def _spy_write(request_id: str, record: dict) -> None:
        observed_writes.append((str(record.get("status")), relay._lock.locked()))
        real_write(request_id, record)

    monkeypatch.setattr(relay_mod, "_write_ledger_record", _spy_write)

    # 1. Undelivered timeout writes timed_out outside lock; racing queue_full writes failed outside lock.
    with bind_desktop_rpc_owner("op:alice"):
        t1 = asyncio.create_task(
            relay.call(
                node,
                relay_mod.NodeRpcMethod.EDGE_MCP_CALL_TOOL.value,
                {"server": "apple-edge", "tool": "reminders_list", "arguments": {}},
                timeout_seconds=5.0,
            )
        )
    try:
        await asyncio.sleep(0)

        # Simulate a concurrent call filling the slot right as the second call writes its in_doubt ledger entry,
        # forcing the post-lock queue_full branch and verifying the FAILED ledger write runs outside _lock.
        relay._max_pending_per_node = 2
        real_spy_triggered = False

        def _racing_spy_write(request_id: str, record: dict) -> None:
            nonlocal real_spy_triggered
            observed_writes.append((str(record.get("status")), relay._lock.locked()))
            if not real_spy_triggered and record.get("status") == "in_doubt":
                real_spy_triggered = True
                relay._max_pending_per_node = 1
            real_write(request_id, record)

        monkeypatch.setattr(relay_mod, "_write_ledger_record", _racing_spy_write)

        with pytest.raises(MeshError) as full_exc:
            with bind_desktop_rpc_owner("op:alice"):
                await relay.call(
                    node,
                    relay_mod.NodeRpcMethod.EDGE_MCP_CALL_TOOL.value,
                    {"server": "apple-edge", "tool": "reminders_list", "arguments": {}},
                    timeout_seconds=5.0,
                )
        assert full_exc.value.status_code == 429
        assert real_spy_triggered is True
        assert ("failed", False) in observed_writes

        monkeypatch.setattr(relay_mod, "_write_ledger_record", _spy_write)
        await fake_clock.wait_for_timers(1)
        fake_clock.advance(6.0)
        with pytest.raises(MeshError) as to_exc:
            await t1
        assert to_exc.value.status_code == 504
        assert ("timed_out", False) in observed_writes
    finally:
        if not t1.done():
            t1.cancel()
            try:
                await t1
            except (asyncio.CancelledError, MeshError):
                pass

    # 2. Delivered timeout keeps in_doubt (never downgraded to timed_out).
    observed_writes.clear()
    with bind_desktop_rpc_owner("op:alice"):
        t2 = asyncio.create_task(
            relay.call(
                node,
                relay_mod.NodeRpcMethod.EDGE_MCP_CALL_TOOL.value,
                {"server": "apple-edge", "tool": "reminders_create", "arguments": {"title": "x"}},
                timeout_seconds=5.0,
            )
        )
    await asyncio.sleep(0)
    polled = await relay.poll(owner_principal_id="op:alice", node_id="mac-lock", wait_seconds=0.0)
    assert polled is not None
    await fake_clock.wait_for_timers(1)
    fake_clock.advance(6.0)
    with pytest.raises(MeshError) as delivered_to_exc:
        await t2
    assert delivered_to_exc.value.status_code == 504
    assert not any(status == "timed_out" for status, _locked in observed_writes)
    entry = relay_mod.get_node_rpc_ledger_entry(polled["request_id"])
    assert entry is not None and entry["status"] == "in_doubt"

    # 3. Undelivered cancel writes failed outside lock.
    observed_writes.clear()
    with bind_desktop_rpc_owner("op:alice"):
        t3 = asyncio.create_task(
            relay.call(
                node,
                relay_mod.NodeRpcMethod.EDGE_MCP_CALL_TOOL.value,
                {"server": "apple-edge", "tool": "reminders_list", "arguments": {}},
                timeout_seconds=5.0,
            )
        )
    await asyncio.sleep(0)
    t3.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t3
    assert ("failed", False) in observed_writes
    assert all(not locked for _status, locked in observed_writes)


@pytest.mark.asyncio
async def test_capability_router_non_mcp_approval_under_full_and_mcp_disabled(
    db, fake_clock, monkeypatch, tmp_path: Path
) -> None:
    from src.nodes.mesh import (
        DeviceMeshSnapshot,
        MeshNodeSummary,
        MeshPlatform,
        NodeCapability,
        NodeCapabilityRiskTier,
    )

    _tailnet_settings(monkeypatch, tmp_path)
    alice, _headers = await _seed_operator_and_headers()
    now_iso = fake_clock.now(timezone.utc).isoformat()
    snapshot = DeviceMeshSnapshot(
        generated_at=now_iso,
        online_count=1,
        total_count=1,
        nodes=(
            MeshNodeSummary(
                node_id="core-host",
                label="Core",
                kind=MeshNodeKind.CORE_HOST,
                platform=MeshPlatform.LINUX,
                status=MeshNodeStatus.ONLINE,
                paired=True,
                revoked=False,
                can_dispatch=True,
                can_revoke=False,
                action_authority=True,
                typed_capabilities=(
                    NodeCapability(
                        id="sandbox:repo",
                        kind=NodeCapabilityKind.CLI,
                        target_node_id="core-host",
                        display_name="Repo Sandbox",
                        state=NodeCapabilityState.READY,
                        risk_tier=NodeCapabilityRiskTier.APPROVAL_REQUIRED,
                    ),
                    NodeCapability(
                        id="mcp:apple-edge",
                        kind=NodeCapabilityKind.MCP_SERVER,
                        target_node_id="core-host",
                        display_name="apple-edge",
                        state=NodeCapabilityState.READY,
                        risk_tier=NodeCapabilityRiskTier.APPROVAL_REQUIRED,
                    ),
                ),
            ),
        ),
    )

    # Non-MCP APPROVAL_REQUIRED stays requires_approval=True even when MCP policy is "full".
    monkeypatch.setattr("src.nodes.capability_router.get_current_mcp_policy_mode", lambda: "full")
    cli_route = resolve_capability_route(
        alice,
        CapabilityRouteRequest(capability_id="sandbox:repo", require_approval_check=True),
        snapshot=snapshot,
    )
    assert cli_route.status is CapabilityRouteStatus.APPROVAL_REQUIRED
    assert cli_route.requires_approval is True

    # MCP_SERVER degrades to DEGRADED/capability_disabled when MCP policy is "disabled".
    monkeypatch.setattr("src.nodes.capability_router.get_current_mcp_policy_mode", lambda: "disabled")
    mcp_route = resolve_capability_route(
        alice,
        CapabilityRouteRequest(server_name="apple-edge"),
        snapshot=snapshot,
    )
    assert mcp_route.status is CapabilityRouteStatus.DEGRADED
    assert mcp_route.reason_code == "capability_disabled"


@pytest.mark.asyncio
async def test_multi_phone_handoff_isolation_revoked_phone_and_sensitive_approve_refusal(
    db, fake_clock, monkeypatch, tmp_path: Path
) -> None:
    _tailnet_settings(monkeypatch, tmp_path)
    monkeypatch.setattr("src.runtime_plugins.coach_seam.coach_seam.journal", lambda: object())
    reset_dedicated_browser_profile_service()
    reset_browser_phone_handoff_service()

    alice, alice_headers = await _seed_operator_and_headers()
    app = _build_app()
    transport = httpx.ASGITransport(app=app, client=_TAILNET_PEER)
    async with httpx.AsyncClient(transport=transport, base_url=_TAILNET_ORIGIN) as client:
        phone1 = (
            await client.post("/api/nodes/pairings/coach-phone", json={"label": "Phone 1"}, headers=alice_headers)
        ).json()
        phone2 = (
            await client.post("/api/nodes/pairings/coach-phone", json={"label": "Phone 2"}, headers=alice_headers)
        ).json()
        p1_headers = {
            "host": _TAILNET_HOST,
            "x-seraph-coach-pairing": phone1["pairing_id"],
            "authorization": f"Bearer {phone1['credential']}",
        }
        p2_headers = {
            "host": _TAILNET_HOST,
            "x-seraph-coach-pairing": phone2["pairing_id"],
            "authorization": f"Bearer {phone2['credential']}",
        }

        dedicated_browser_profile_service.configure(
            alice.principal.principal_id,
            alice.session_id,
            profile_slug="work-chrome",
            allowed_origins=["https://example.com"],
            acknowledge_dedicated_only=True,
        )
        handoff = await browser_phone_handoff_service.create_handoff(
            alice,
            origin="https://example.com",
            reason=HandoffReason.TWO_FACTOR_AUTH,
            challenge_digest="e" * 64,
            phone_node_id=f"phone:{phone1['pairing_id']}",
        )

        # Phone 2 (same owner, different pairing_id) cannot list or resolve Phone 1's handoff.
        p2_list = await client.get("/api/browser/dedicated-profile/handoffs", headers=p2_headers)
        assert p2_list.status_code == 200
        assert p2_list.json()["handoffs"] == []
        p2_resolve = await client.post(
            f"/api/browser/dedicated-profile/handoffs/{handoff['handoff_id']}/resolve",
            json={"resolution": "cleared", "expected_challenge_digest": "e" * 64},
            headers=p2_headers,
        )
        assert p2_resolve.status_code == 404

        # Phone 1 can see it; after revocation Phone 1 fails closed with 401.
        assert len((await client.get("/api/browser/dedicated-profile/handoffs", headers=p1_headers)).json()["handoffs"]) == 1
        rev = await client.post(
            f"/api/nodes/pairings/coach-phone/{phone1['pairing_id']}/revoke",
            headers=alice_headers,
        )
        assert rev.status_code == 200
        revoked_resolve = await client.post(
            f"/api/browser/dedicated-profile/handoffs/{handoff['handoff_id']}/resolve",
            json={"resolution": "cleared", "expected_challenge_digest": "e" * 64},
            headers=p1_headers,
        )
        assert revoked_resolve.status_code == 401

        # Sensitive operator mutation: phone approve is refused (403), phone deny is allowed (200).
        sens = await approval_repository.get_or_create_pending(
            session_id=alice.session_id,
            tool_name="shell_execute",
            risk_level="high",
            summary="Execute shell command",
            fingerprint="fp-shell-1836",
            details={
                "conversation_id": alice.session_id,
                "owner_principal_id": alice.principal.principal_id,
                "operator_session_id": alice.session_id,
            },
        )
        reloaded_sens = await approval_repository.get(sens.id)
        assert reloaded_sens is not None
        sens_digest = approval_decision_digest(reloaded_sens)

        approve_blocked = await client.post(
            f"/api/approvals/{sens.id}/decide",
            json={"decision": "approve", "expected_digest": sens_digest},
            headers=p2_headers,
        )
        assert approve_blocked.status_code == 403
        assert approve_blocked.json()["detail"]["code"] == "coach_phone_approval_cockpit_required"

        deny_ok = await client.post(
            f"/api/approvals/{sens.id}/decide",
            json={"decision": "deny", "expected_digest": sens_digest},
            headers=p2_headers,
        )
        assert deny_ok.status_code == 200, deny_ok.text
        assert deny_ok.json()["status"] == "denied"

"""PR B1 tests: end-to-end outbound Desktop Control RPC relay over FastAPI ASGI.

Zero injected ``rpc_caller``: requests flow through real ``OperatorAuthMiddleware``,
``get_desktop_control_service()``, ``DaemonAccessibilityAdapter(rpc_caller=desktop_rpc_relay.call)``,
``dispatch_to_mesh_node``, ``GET /api/nodes/edge/desktop-rpc/poll``, and
``POST /api/nodes/edge/desktop-rpc/{request_id}/result``.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from config.settings import settings
from src.api.catalog import install_catalog_item_by_name
from src.api.desktop_control import (
    router as desktop_control_router,
    set_desktop_control_service,
)
from src.api.nodes import router as nodes_router
from src.auth.middleware import OperatorAuthMiddleware
from src.auth.service import create_session
from src.extensions.paired_edge import (
    DEFAULT_NODE_EXTENSION_ID,
    DEFAULT_NODE_REFERENCE,
    create_pairing,
)
from src.extensions.state import (
    load_extension_state_payload,
    save_extension_state_payload,
    set_node_adapter_pairing_entry,
)
from src.nodes.desktop_rpc_relay import (
    DesktopRpcRelay,
    DesktopRpcSubmitStatus,
    bind_desktop_rpc_owner,
    desktop_rpc_relay,
    reset_desktop_rpc_relay,
)
from src.nodes.mesh import MeshError
from src.utils.clock import get_clock
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")

ORIGIN = "http://127.0.0.1:3001"
HOST = "127.0.0.1:8004"


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(OperatorAuthMiddleware)
    app.include_router(desktop_control_router, prefix="/api")
    app.include_router(nodes_router, prefix="/api")
    return app


async def _seed_operator() -> tuple[str, str]:
    """Create a real OperatorSession via auth service and return (principal_id, cookie_token)."""
    token, operator = await create_session()
    return operator.principal.principal_id, token


async def _pair_desktop_node(
    *,
    owner_principal_id: str,
    device_id: str,
    pairing_id: str,
    desktop_control_enabled: bool = True,
    last_seen_delta: timedelta = timedelta(seconds=5),
) -> tuple[str, dict[str, str]]:
    """Install the bundled bridge extension and persist a vault-backed desktop daemon pairing."""
    install_result = install_catalog_item_by_name(DEFAULT_NODE_EXTENSION_ID)
    assert install_result.get("ok") or install_result.get("status") == "already_installed"
    payload = load_extension_state_payload()
    entry, credential, _revision = await create_pairing(
        payload,
        extension_id=DEFAULT_NODE_EXTENSION_ID,
        reference=DEFAULT_NODE_REFERENCE,
        name="openclaw-device",
        device_id=device_id,
        pairing_id=pairing_id,
        owner_principal_id=owner_principal_id,
        label="Work Mac",
        capability_scope="media.ingest",
        data_purpose="screen_capture",
        expected_revision=int(payload.get("revision") or 0),
    )
    now = get_clock().now(timezone.utc)
    entry["last_seen_at"] = (now - last_seen_delta).isoformat()
    entry["platform"] = "macos"
    entry["desktop_control_enabled"] = desktop_control_enabled
    set_node_adapter_pairing_entry(
        payload,
        extension_id=DEFAULT_NODE_EXTENSION_ID,
        reference=DEFAULT_NODE_REFERENCE,
        name="openclaw-device",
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
    raise AssertionError("desktop RPC request never appeared on poll endpoint")


@pytest.mark.asyncio
async def test_asgi_end_to_end_desktop_control_rpc_relay_no_injected_caller(
    db,
    fake_clock,
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "operator_auth_secret", "b1-test-auth-secret")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "127.0.0.1,localhost")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    set_desktop_control_service(None)
    reset_desktop_rpc_relay()

    owner_principal_id, cookie_token = await _seed_operator()
    _credential, edge_headers = await _pair_desktop_node(
        owner_principal_id=owner_principal_id,
        device_id="mac-alice-1",
        pairing_id="pair-alice-1",
    )
    op_headers = {
        "host": HOST,
        "origin": ORIGIN,
        "cookie": f"{settings.operator_auth_cookie_name}={cookie_token}",
    }

    app = _build_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50123))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{HOST}") as client:
        # Unauthenticated poll is refused.
        unauth = await client.get("/api/nodes/edge/desktop-rpc/poll", headers={"host": HOST})
        assert unauth.status_code in (401, 403)

        # Authenticated empty poll returns 204.
        empty = await client.get(
            "/api/nodes/edge/desktop-rpc/poll",
            params={"wait_seconds": 0},
            headers=edge_headers,
        )
        assert empty.status_code == 204

        # Enable desktop control and grant com.example.notes read_tree.
        toggle = await client.post(
            "/api/desktop-control/toggle",
            json={"enabled": True},
            headers=op_headers,
        )
        assert toggle.status_code == 200, toggle.text
        grants = await client.put(
            "/api/desktop-control/grants",
            json={"grants": [{"app_id": "com.example.notes", "allowed_actions": ["read_tree"]}]},
            headers=op_headers,
        )
        assert grants.status_code == 200, grants.text

        # Fire POST /api/desktop-control/read-tree with NO injected rpc_caller.
        read_task = asyncio.create_task(
            client.post(
                "/api/desktop-control/read-tree",
                json={"app_id": "com.example.notes"},
                headers=op_headers,
            )
        )
        polled = await _wait_until_polled(client, edge_headers)
        assert polled["method"] == "desktop.read_tree"
        assert polled["params"] == {"app_id": "com.example.notes"}
        assert polled["approval_token"] is None
        assert isinstance(polled["expires_at"], str) and polled["expires_at"].endswith("Z")

        # Paired node posts valid result envelope.
        result_resp = await client.post(
            f"/api/nodes/edge/desktop-rpc/{polled['request_id']}/result",
            json={
                "status": "ok",
                "result": {
                    "app_id": "com.example.notes",
                    "window_title": "Scratchpad",
                    "nodes": [
                        {
                            "element_id": "editor-1",
                            "role": "AXTextArea",
                            "label": "Body",
                            "enabled": True,
                            "bounds": {"x": 10.0, "y": 20.0, "width": 300.0, "height": 200.0},
                            "children": [],
                        }
                    ],
                },
            },
            headers=edge_headers,
        )
        assert result_resp.status_code == 200, result_resp.text
        assert result_resp.json() == {"accepted": True, "request_id": polled["request_id"]}

        # Single-use enforcement: replay POST returns 409.
        replay = await client.post(
            f"/api/nodes/edge/desktop-rpc/{polled['request_id']}/result",
            json={"status": "ok", "result": {"app_id": "com.example.notes", "nodes": []}},
            headers=edge_headers,
        )
        assert replay.status_code == 409

        read_resp = await read_task
        assert read_resp.status_code == 200, read_resp.text
        body = read_resp.json()
        assert body["app_id"] == "com.example.notes"
        assert body["window_title"] == "Scratchpad"
        assert body["nodes"][0]["element_id"] == "editor-1"

        # Also exercise POST /api/nodes/mesh/{node_id}/dispatch with action=desktop_rpc.
        mesh_task = asyncio.create_task(
            client.post(
                "/api/nodes/mesh/mac-alice-1/dispatch",
                json={
                    "action": "desktop_rpc",
                    "tool_name": "desktop.frontmost_app",
                    "arguments": {},
                    "confirmed": True,
                },
                headers=op_headers,
            )
        )
        polled_mesh = await _wait_until_polled(client, edge_headers)
        assert polled_mesh["method"] == "desktop.frontmost_app"
        assert polled_mesh["params"] == {}
        mesh_post = await client.post(
            f"/api/nodes/edge/desktop-rpc/{polled_mesh['request_id']}/result",
            json={"status": "ok", "result": {"status": "ok", "result": {"app_id": "com.example.notes"}}},
            headers=edge_headers,
        )
        assert mesh_post.status_code == 200, mesh_post.text
        mesh_resp = await mesh_task
        assert mesh_resp.status_code == 200, mesh_resp.text
        mesh_body = mesh_resp.json()
        assert mesh_body["action"] == "desktop_rpc"
        assert mesh_body["status"] == "completed"
        assert "com.example.notes" in (mesh_body["output"] or "")

        # Unconfirmed DESKTOP_RPC dispatch fails closed with 403.
        unconfirmed = await client.post(
            "/api/nodes/mesh/mac-alice-1/dispatch",
            json={
                "action": "desktop_rpc",
                "tool_name": "desktop.frontmost_app",
                "arguments": {},
                "confirmed": False,
            },
            headers=op_headers,
        )
        assert unconfirmed.status_code == 403


@pytest.mark.asyncio
async def test_asgi_offline_and_unresponsive_node_return_503_or_504(
    db,
    fake_clock,
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "operator_auth_secret", "b1-test-auth-secret-2")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "127.0.0.1,localhost")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    set_desktop_control_service(None)
    reset_desktop_rpc_relay()

    owner_principal_id, cookie_token = await _seed_operator()
    op_headers = {
        "host": HOST,
        "origin": ORIGIN,
        "cookie": f"{settings.operator_auth_cookie_name}={cookie_token}",
    }

    # 1. Offline node (>30 minutes since last_seen_at) returns 503 immediately.
    await _pair_desktop_node(
        owner_principal_id=owner_principal_id,
        device_id="mac-bob-1",
        pairing_id="pair-bob-1",
        last_seen_delta=timedelta(minutes=45),
    )
    app = _build_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50124))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{HOST}") as client:
        assert (
            await client.post(
                "/api/desktop-control/toggle",
                json={"enabled": True},
                headers=op_headers,
            )
        ).status_code == 200
        assert (
            await client.put(
                "/api/desktop-control/grants",
                json={"grants": [{"app_id": "com.example.notes", "allowed_actions": ["read_tree"]}]},
                headers=op_headers,
            )
        ).status_code == 200

        offline_resp = await client.post(
            "/api/desktop-control/read-tree",
            json={"app_id": "com.example.notes"},
            headers=op_headers,
        )
        assert offline_resp.status_code == 503, offline_resp.text

        # 2. Online-but-unresponsive node (heartbeat fresh, never posts result) returns 504 on expiry.
        payload = load_extension_state_payload()
        from src.extensions.paired_edge import current_pairing

        entry, _ = current_pairing(
            payload,
            extension_id=DEFAULT_NODE_EXTENSION_ID,
            reference=DEFAULT_NODE_REFERENCE,
            name="openclaw-device",
        )
        entry = dict(entry)
        entry["last_seen_at"] = get_clock().now(timezone.utc).isoformat()
        set_node_adapter_pairing_entry(
            payload,
            extension_id=DEFAULT_NODE_EXTENSION_ID,
            reference=DEFAULT_NODE_REFERENCE,
            name="openclaw-device",
            pairing=entry,
        )
        save_extension_state_payload(payload, expected_revision=int(payload.get("revision") or 0))

        unresponsive_task = asyncio.create_task(
            client.post(
                "/api/desktop-control/read-tree",
                json={"app_id": "com.example.notes"},
                headers=op_headers,
            )
        )
        wait_timer = asyncio.create_task(fake_clock.wait_for_timers(1))
        done, _pending = await asyncio.wait(
            {wait_timer, unresponsive_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if unresponsive_task in done:
            wait_timer.cancel()
            try:
                await wait_timer
            except asyncio.CancelledError:
                pass
            early_resp = await unresponsive_task
            pytest.fail(
                f"expected pending desktop RPC timer, got early {early_resp.status_code}: {early_resp.text}"
            )
        await wait_timer
        fake_clock.advance(31.0)
        unresponsive_resp = await unresponsive_task
        assert unresponsive_resp.status_code == 504, unresponsive_resp.text


@pytest.mark.asyncio
async def test_relay_ownership_queue_cap_long_poll_and_cleanup(fake_clock) -> None:
    relay = DesktopRpcRelay(default_timeout_seconds=10.0, max_pending_per_node=2)
    node_a = SimpleNamespace(node_id="mac-a")

    # Missing bound owner fails closed.
    with pytest.raises(MeshError) as exc:
        await relay.call(node_a, "desktop.frontmost_app", {})
    assert exc.value.status_code == 403

    # Long-poll wakes up causally on enqueue.
    poll_task = asyncio.create_task(
        relay.poll(owner_principal_id="op:alice", node_id="mac-a", wait_seconds=5.0)
    )
    await asyncio.sleep(0)
    with bind_desktop_rpc_owner("op:alice"):
        call1 = asyncio.create_task(relay.call(node_a, "desktop.frontmost_app", {}))
    polled = await poll_task
    assert polled is not None
    assert polled["method"] == "desktop.frontmost_app"

    # Cross-owner and wrong-node result submissions fail closed as NOT_FOUND.
    assert (
        relay.submit_result(
            owner_principal_id="op:mallory",
            node_id="mac-a",
            request_id=polled["request_id"],
            response={"status": "ok", "result": {"app_id": "evil"}},
        )
        is DesktopRpcSubmitStatus.NOT_FOUND
    )
    assert (
        relay.submit_result(
            owner_principal_id="op:alice",
            node_id="mac-other",
            request_id=polled["request_id"],
            response={"status": "ok", "result": {"app_id": "evil"}},
        )
        is DesktopRpcSubmitStatus.NOT_FOUND
    )

    # Queue cap enforced cleanly.
    with bind_desktop_rpc_owner("op:alice"):
        call2 = asyncio.create_task(relay.call(node_a, "desktop.read_tree", {"app_id": "app.2"}))
    await asyncio.sleep(0)
    with pytest.raises(MeshError) as cap_exc:
        with bind_desktop_rpc_owner("op:alice"):
            await relay.call(node_a, "desktop.read_tree", {"app_id": "app.3"})
    assert cap_exc.value.status_code == 429

    # Valid completion resolves once and blocks replay.
    assert (
        relay.submit_result(
            owner_principal_id="op:alice",
            node_id="mac-a",
            request_id=polled["request_id"],
            response={"status": "ok", "result": {"app_id": "com.example.notes"}},
        )
        is DesktopRpcSubmitStatus.ACCEPTED
    )
    assert (
        relay.submit_result(
            owner_principal_id="op:alice",
            node_id="mac-a",
            request_id=polled["request_id"],
            response={"status": "ok", "result": {"app_id": "replay"}},
        )
        is DesktopRpcSubmitStatus.ALREADY_COMPLETED
    )
    assert (await call1)["result"]["app_id"] == "com.example.notes"

    # Cancellation cleans up pending slot.
    call2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call2
    assert await relay.poll(owner_principal_id="op:alice", node_id="mac-a", wait_seconds=0.0) is None
    assert not desktop_rpc_relay._in_flight

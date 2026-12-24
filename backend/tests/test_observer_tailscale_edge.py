"""Paired macOS daemon transport over Tailscale Serve HTTPS (#1600).

Provider-free: uses ASGI transport with synthetic tailnet/non-tailnet client
addresses and isolated SQLite; never sends live model or network calls.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import io
from pathlib import Path

from fastapi import FastAPI
import httpx
import pytest

from config.settings import settings
from src.api import goals, nodes, observer, settings as settings_api
from src.auth.middleware import OperatorAuthMiddleware
from src.auth.service import create_session
from src.auth.tailscale_transport import is_tailscale_hostname, is_tailscale_https_transport
from src.observer import local_capture_upload, screenshot_folder_source
from src.observer.native_notification_queue import native_notification_queue

TS_HOST = "jupyter.tail123.ts.net"
TS_ORIGIN = f"https://{TS_HOST}"
DEVICE = "mac-edge-ts-1"
PAIRING = "pair-edge-ts-1"
WORKER = "mac-worker-1"


def _png(color: tuple[int, int, int] = (12, 34, 56)) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (24, 24), color)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _write_edge_extension(workspace: Path) -> None:
    package = workspace / "extensions" / "paired-edge"
    nodes_dir = package / "connectors" / "nodes"
    nodes_dir.mkdir(parents=True)
    (package / "manifest.yaml").write_text(
        "id: seraph.openclaw-device-bridge\n"
        "version: 2026.9.11\n"
        "display_name: Paired edge test package\n"
        "kind: connector-pack\n"
        "compatibility:\n"
        "  seraph: \">=2026.4.11\"\n"
        "publisher:\n"
        "  name: Seraph\n"
        "trust: local\n"
        "contributes:\n"
        "  node_adapters:\n"
        "    - connectors/nodes/device.yaml\n",
        encoding="utf-8",
    )
    (nodes_dir / "device.yaml").write_text(
        "name: paired-device\n"
        "description: Provider-free paired edge.\n"
        "adapter_kind: device\n"
        "enabled: false\n"
        "capabilities:\n"
        "  - capture\n",
        encoding="utf-8",
    )


def _daemon_headers(credential: str, *, worker_id: str = WORKER, **overrides: str) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {credential}",
        "X-Seraph-Node-Device": DEVICE,
        "X-Seraph-Node-Pairing": PAIRING,
        "X-Seraph-Daemon-Id": worker_id,
    }
    headers.update(overrides)
    return headers


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("jupyter.tail123.ts.net", True),
        ("Jupyter.Tail123.ts.net.", True),
        ("a.b.tail123.ts.net", True),
        ("jupyter.ts.net", False),
        ("login.ts.net", False),
        ("jupyter.tail123.ts.net..", False),
        ("ts.net", False),
        (".ts.net", False),
        ("a..ts.net", False),
        ("evil-ts.net", False),
        ("jupyter.ts.net.example.com", False),
    ],
)
def test_tailscale_hostname_validation(host, expected):
    assert is_tailscale_hostname(host) is expected


@pytest.mark.parametrize(
    ("scheme", "host", "peer", "expected"),
    [
        ("https", "jupyter.tail123.ts.net", "100.64.1.10", True),
        ("https", "jupyter.tail123.ts.net", "fd7a:115c:a1e0::5", True),
        ("https", "jupyter.tail123.ts.net", "::ffff:100.64.1.10", True),
        ("http", "jupyter.tail123.ts.net", "100.64.1.10", False),
        ("https", "jupyter.example.com", "100.64.1.10", False),
        ("https", "jupyter.tail123.ts.net", "198.51.100.10", False),
        ("https", "jupyter.tail123.ts.net", "127.0.0.1", False),
    ],
)
def test_tailscale_transport_validation(scheme, host, peer, expected):
    assert is_tailscale_https_transport(scheme=scheme, host=host, peer=peer) is expected


@pytest.fixture
async def tailscale_env(tmp_path, monkeypatch, async_db):
    workspace = tmp_path / "workspace"
    _write_edge_extension(workspace)
    shots = tmp_path / "shots"
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "deployment_environment", "test")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_local_no_login", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "tailscale-edge-test-secret")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", f"test,localhost,{TS_HOST}")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", f"https://test,{TS_ORIGIN}")
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(shots))
    monkeypatch.setenv("SERAPH_SCREEN_ANALYSIS_ENABLED", "1")
    monkeypatch.setattr(screenshot_folder_source, "screenshot_semantic_analysis_enabled", lambda: True)
    local_capture_upload.upload_rate_limiter.reset()

    token, operator = await create_session()
    app = FastAPI()
    app.add_middleware(OperatorAuthMiddleware)
    app.include_router(nodes.router, prefix="/api")
    app.include_router(observer.router, prefix="/api")
    app.include_router(settings_api.router, prefix="/api")
    app.include_router(goals.router, prefix="/api")

    loopback_transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 44321))
    async with httpx.AsyncClient(transport=loopback_transport, base_url="https://test") as operator_client:
        operator_client.cookies.set(settings.operator_auth_cookie_name, token)
        pair = await operator_client.post(
            "/api/nodes/pairings/pair",
            headers={"Origin": "https://test"},
            json={
                "extension_id": "seraph.openclaw-device-bridge",
                "reference": "connectors/nodes/device.yaml",
                "device_id": DEVICE,
                "pairing_id": PAIRING,
                "label": "MacBook Pro over Tailscale",
            },
        )
        assert pair.status_code == 200, pair.text
        credential = pair.json()["credential"]
        yield {
            "app": app,
            "operator": operator,
            "operator_client": operator_client,
            "credential": credential,
            "token": token,
        }
    local_capture_upload.upload_rate_limiter.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize("peer", ["100.64.1.10", "fd7a:115c:a1e0::10"])
async def test_paired_daemon_works_over_tailscale_https(tailscale_env, peer):
    app = tailscale_env["app"]
    operator = tailscale_env["operator"]
    headers = _daemon_headers(tailscale_env["credential"])

    transport = httpx.ASGITransport(app=app, client=(peer, 51234))
    async with httpx.AsyncClient(transport=transport, base_url=TS_ORIGIN) as daemon:
        screen_settings = await daemon.get("/api/settings/screen-analysis", headers=headers)
        assert screen_settings.status_code == 200, screen_settings.text
        assert "enabled" in screen_settings.json()

        context = await daemon.post(
            "/api/observer/context",
            headers=headers,
            json={"active_window": "Code — main.py", "user_present": True},
        )
        assert context.status_code == 200, context.text

        capture = await daemon.post(
            "/api/observer/captures",
            headers=headers,
            json={
                "capture_id": "cap-ts-0001",
                "app_name": "Code",
                "window_title": "main.py",
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "content_base64": base64.b64encode(_png()).decode("ascii"),
            },
        )
        assert capture.status_code == 201, capture.text
        assert capture.json()["status"] == "accepted"

        queued = await native_notification_queue.enqueue(
            intervention_id=None,
            intervention_type="checkin",
            title="Seraph",
            body="Evening check-in",
            urgency=1,
            owner_principal_id=operator.principal.principal_id,
            operator_session_id=operator.session_id,
        )
        polled = await daemon.get(
            "/api/observer/notifications/next",
            params={"worker_id": WORKER},
            headers=headers,
        )
        assert polled.status_code == 200, polled.text
        claimed = polled.json()["notification"]
        assert claimed is not None and claimed["id"] == queued.id

        attempted = await daemon.post(
            f"/api/observer/notifications/{queued.id}/display-attempted",
            headers=headers,
            json={"worker_id": WORKER, "fencing_token": claimed["fencing_token"]},
        )
        assert attempted.status_code == 200 and attempted.json()["display_attempted"] is True

        acked = await daemon.post(
            f"/api/observer/notifications/{queued.id}/ack",
            headers=headers,
            json={"worker_id": WORKER, "fencing_token": claimed["fencing_token"]},
        )
        assert acked.status_code == 200 and acked.json()["acked"] is True

        # Also exercise fail receipt over Tailscale HTTPS.
        queued_fail = await native_notification_queue.enqueue(
            intervention_id=None,
            intervention_type="checkin",
            title="Seraph",
            body="Retry check-in",
            urgency=1,
            owner_principal_id=operator.principal.principal_id,
            operator_session_id=operator.session_id,
        )
        polled_fail = await daemon.get(
            "/api/observer/notifications/next",
            params={"worker_id": WORKER},
            headers=headers,
        )
        assert polled_fail.status_code == 200 and polled_fail.json()["notification"]["id"] == queued_fail.id
        failed_resp = await daemon.post(
            f"/api/observer/notifications/{queued_fail.id}/fail",
            headers=headers,
            json={
                "worker_id": WORKER,
                "fencing_token": polled_fail.json()["notification"]["fencing_token"],
                "reason": "display_failed",
            },
        )
        assert failed_resp.status_code == 200 and failed_resp.json()["failed"] is True

        # Non-daemon routes stay closed to the daemon pairing headers.
        goals_resp = await daemon.get("/api/goals", headers=headers)
        assert goals_resp.status_code == 401
        put_settings = await daemon.put(
            "/api/settings/screen-analysis",
            headers=headers,
            json={"enabled": False},
        )
        assert put_settings.status_code == 403


@pytest.mark.asyncio
async def test_tailscale_daemon_rejects_downgraded_hosts_peers_cookies_origin_and_revoked_pairings(tailscale_env):
    app = tailscale_env["app"]
    operator_client = tailscale_env["operator_client"]
    headers = _daemon_headers(tailscale_env["credential"])

    # 1. Plain HTTP over tailnet peer -> 403
    http_transport = httpx.ASGITransport(app=app, client=("100.64.1.10", 51234))
    async with httpx.AsyncClient(transport=http_transport, base_url=f"http://{TS_HOST}") as client:
        for method, path in (
            ("GET", "/api/settings/screen-analysis"),
            ("GET", "/api/observer/notifications/next?worker_id=mac-worker-1"),
            ("POST", "/api/observer/context"),
            ("POST", "/api/observer/captures"),
        ):
            resp = await client.request(method, path, headers=headers, json={"active_window": "Code"})
            assert resp.status_code == 403, f"{method} {path}: {resp.text}"
            assert resp.json()["detail"]["code"] == "daemon_edge_transport_denied"

    # 2. Non-tailnet public peer even over https://*.ts.net -> 403
    public_transport = httpx.ASGITransport(app=app, client=("198.51.100.10", 51234))
    async with httpx.AsyncClient(transport=public_transport, base_url=TS_ORIGIN) as client:
        resp = await client.get("/api/settings/screen-analysis", headers=headers)
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "daemon_edge_transport_denied"
        unpaired_probe = await client.post("/api/observer/captures", json={"active_window": "Code"})
        assert unpaired_probe.status_code == 403
        # Attaching an allowed Origin does not let POST /api/observer/captures bypass transport/auth.
        capture_with_origin = await client.post(
            "/api/observer/captures",
            headers={**headers, "Origin": TS_ORIGIN},
            json={
                "capture_id": "cap-ts-bypass",
                "app_name": "Code",
                "window_title": "main.py",
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "content_base64": base64.b64encode(_png()).decode("ascii"),
            },
        )
        assert capture_with_origin.status_code == 401
        capture_with_cookie_and_origin = await client.post(
            "/api/observer/captures",
            headers={**headers, "Origin": TS_ORIGIN, "Cookie": f"{settings.operator_auth_cookie_name}={tailscale_env['token']}"},
            json={
                "capture_id": "cap-ts-bypass-2",
                "app_name": "Code",
                "window_title": "main.py",
                "captured_at": datetime.now(timezone.utc).isoformat(),
                "content_base64": base64.b64encode(_png()).decode("ascii"),
            },
        )
        assert capture_with_cookie_and_origin.status_code == 401

    # 2b. Smuggled duplicate daemon/host/credential headers and non-loopback forwarded hops -> 403
    async with httpx.AsyncClient(transport=http_transport, base_url=TS_ORIGIN) as client:
        for extra_headers, expected_codes in (
            ([("x-seraph-node-pairing", PAIRING)], {"daemon_edge_transport_denied"}),
            ([("authorization", f"Bearer {tailscale_env['credential']}")], {"daemon_edge_transport_denied"}),
            ([("x-seraph-node-credential", tailscale_env["credential"])], {"daemon_edge_transport_denied"}),
            ([("host", TS_HOST), ("host", "evil.example.invalid")], {"daemon_edge_transport_denied", "origin_forbidden"}),
        ):
            raw_headers = list(headers.items()) + extra_headers
            smuggled = await client.get("/api/settings/screen-analysis", headers=raw_headers)
            assert smuggled.status_code == 403, f"{extra_headers}: {smuggled.text}"
            assert smuggled.json()["detail"]["code"] in expected_codes

    loopback_transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 51234))
    async with httpx.AsyncClient(transport=loopback_transport, base_url=TS_ORIGIN) as client:
        for bad_fwd in (
            {"X-Real-IP": "198.51.100.10"},
            {"Forwarded": "for=198.51.100.10"},
            {"X-Forwarded-For": "198.51.100.10"},
        ):
            fwd_resp = await client.get("/api/settings/screen-analysis", headers={**headers, **bad_fwd})
            assert fwd_resp.status_code == 403, fwd_resp.text
            assert fwd_resp.json()["detail"]["code"] == "daemon_edge_transport_denied"

    # 3. Non-.ts.net host over tailnet peer -> 403
    async with httpx.AsyncClient(transport=http_transport, base_url="https://test") as client:
        resp = await client.post("/api/observer/context", headers=headers, json={"active_window": "Code"})
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "daemon_edge_transport_denied"

    # 4. Origin or Cookie header keeps browser rules; daemon headers never bypass them.
    async with httpx.AsyncClient(transport=http_transport, base_url=TS_ORIGIN) as client:
        with_origin = await client.post(
            "/api/observer/context",
            headers={**headers, "Origin": TS_ORIGIN},
            json={"active_window": "Code"},
        )
        assert with_origin.status_code == 401
        with_cookie = await client.post(
            "/api/observer/context",
            headers={**headers, "Cookie": f"{settings.operator_auth_cookie_name}=invalid-session"},
            json={"active_window": "Code"},
        )
        assert with_cookie.status_code == 403
        assert with_cookie.json()["detail"]["code"] == "mutation_origin_required"
        settings_with_cookie = await client.get(
            "/api/settings/screen-analysis",
            headers={**headers, "Cookie": f"{settings.operator_auth_cookie_name}=invalid-session"},
        )
        assert settings_with_cookie.status_code == 401

    # 5. Revoked pairing is refused across all daemon endpoints over Tailscale HTTPS.
    revoke = await operator_client.post(
        "/api/nodes/pairings/revoke",
        headers={"Origin": "https://test"},
        json={
            "extension_id": "seraph.openclaw-device-bridge",
            "reference": "connectors/nodes/device.yaml",
            "reason": "test_revocation",
        },
    )
    assert revoke.status_code == 200
    async with httpx.AsyncClient(transport=http_transport, base_url=TS_ORIGIN) as client:
        for method, path in (
            ("GET", "/api/settings/screen-analysis"),
            ("GET", "/api/observer/notifications/next?worker_id=mac-worker-1"),
            ("POST", "/api/observer/context"),
        ):
            denied = await client.request(method, path, headers=headers, json={"active_window": "Code"})
            assert denied.status_code == 403, denied.text


@pytest.mark.asyncio
async def test_local_no_login_mode_still_refuses_tailnet_peer(tmp_path, monkeypatch, async_db):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "deployment_environment", "development")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_local_no_login", True)
    monkeypatch.setattr(settings, "operator_auth_secret", "")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", TS_HOST)
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", TS_ORIGIN)

    app = FastAPI()
    app.add_middleware(OperatorAuthMiddleware)
    app.include_router(observer.router, prefix="/api")
    app.include_router(settings_api.router, prefix="/api")
    transport = httpx.ASGITransport(app=app, client=("100.64.1.10", 51234))
    async with httpx.AsyncClient(transport=transport, base_url=TS_ORIGIN) as client:
        for method, path in (
            ("GET", "/api/settings/screen-analysis"),
            ("POST", "/api/observer/context"),
            ("POST", "/api/observer/captures"),
        ):
            resp = await client.request(
                method,
                path,
                headers=_daemon_headers("unused"),
                json={"active_window": "Code"},
            )
            assert resp.status_code == 403, f"{method} {path}: {resp.text}"
            assert resp.json()["detail"]["code"] == "local_peer_forbidden"


@pytest.mark.asyncio
async def test_daemon_and_phone_pairings_stay_strictly_scoped_over_tailscale(tailscale_env, monkeypatch):
    from src.api import coach as coach_api
    from src.extensions.node_pairing import NodePairingPolicy
    from src.extensions.paired_edge import create_pairing
    from src.extensions.state import load_extension_state_payload
    from src.runtime_plugins.coach_seam import coach_seam

    app = tailscale_env["app"]
    app.include_router(coach_api.router, prefix="/api")
    operator = tailscale_env["operator"]
    monkeypatch.setattr(coach_seam, "journal", lambda: object())

    phone_pairing_id = "pairing-0123456789abcdef0123456789abcdef"
    phone_device_id = "phone-0123456789abcdef0123456789abcdef"
    payload = load_extension_state_payload()
    _entry, phone_secret, _ = await create_pairing(
        payload,
        extension_id="seraph.coach-phone",
        reference=f"coach-phone/{phone_pairing_id}",
        name=phone_pairing_id,
        device_id=phone_device_id,
        pairing_id=phone_pairing_id,
        owner_principal_id=operator.principal.principal_id,
        label="Test iPhone",
        capability_scope="coach.use",
        data_purpose="coach_private",
        policy=NodePairingPolicy(allowed_capabilities=("coach.use",), allowed_data_purposes=("coach_private",)),
        expected_revision=int(payload.get("revision") or 0),
    )
    phone_headers = {
        "x-seraph-coach-pairing": phone_pairing_id,
        "authorization": f"Bearer {phone_secret}",
    }
    daemon_headers = _daemon_headers(tailscale_env["credential"])
    transport = httpx.ASGITransport(app=app, client=("100.64.1.10", 51234))
    async with httpx.AsyncClient(transport=transport, base_url=TS_ORIGIN) as client:
        # Coach phone pairing cannot access daemon routes (gets 403 coach_phone_scope_forbidden).
        assert (await client.get("/api/settings/screen-analysis", headers=phone_headers)).status_code == 403
        assert (
            await client.post("/api/observer/context", headers=phone_headers, json={"active_window": "Code"})
        ).status_code == 403
        # Presenting Coach phone secret in daemon pairing headers also fails closed.
        cross_headers = {
            "Authorization": f"Bearer {phone_secret}",
            "X-Seraph-Node-Device": phone_device_id,
            "X-Seraph-Node-Pairing": phone_pairing_id,
            "X-Seraph-Node-Extension": "seraph.coach-phone",
            "X-Seraph-Node-Reference": f"coach-phone/{phone_pairing_id}",
        }
        assert (await client.get("/api/settings/screen-analysis", headers=cross_headers)).status_code in {401, 403}
        # Desktop daemon credential cannot pass as a Coach phone pairing.
        daemon_as_phone = {
            "x-seraph-coach-pairing": PAIRING,
            "authorization": f"Bearer {tailscale_env['credential']}",
        }
        assert (await client.get("/api/coach/journal/records", headers=daemon_as_phone)).status_code == 401
        assert (await client.get("/api/coach/journal/records", headers=daemon_headers)).status_code == 401


@pytest.mark.asyncio
async def test_one_click_desktop_daemon_pairing_installs_bridge_and_authenticates_tailscale_upload(
    tmp_path, monkeypatch, async_db,
):
    from src.extensions.node_pairing import NodePairingPolicy
    from src.extensions.paired_edge import create_pairing
    from src.extensions.state import load_extension_state_payload

    workspace = tmp_path / "clean-workspace"
    workspace.mkdir(parents=True)
    shots = tmp_path / "shots"
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    monkeypatch.setattr(settings, "deployment_environment", "test")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_local_no_login", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "tailscale-edge-test-secret")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", f"test,localhost,{TS_HOST}")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", f"https://test,{TS_ORIGIN}")
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(shots))
    local_capture_upload.upload_rate_limiter.reset()

    token1, operator1 = await create_session()
    token2, _operator2 = await create_session()
    app = FastAPI()
    app.add_middleware(OperatorAuthMiddleware)
    app.include_router(nodes.router, prefix="/api")
    app.include_router(observer.router, prefix="/api")
    app.include_router(settings_api.router, prefix="/api")

    loopback_transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 44321))
    try:
        async with httpx.AsyncClient(transport=loopback_transport, base_url="https://test") as op1_client:
            op1_client.cookies.set(settings.operator_auth_cookie_name, token1)
            empty_list = await op1_client.get("/api/nodes/pairings/desktop-daemon")
            assert empty_list.status_code == 200, empty_list.text
            assert empty_list.headers.get("cache-control") == "no-store"
            assert empty_list.json() == {"pairings": []}

            pair_resp = await op1_client.post(
                "/api/nodes/pairings/desktop-daemon",
                headers={"Origin": "https://test"},
                json={"label": "Pawel Mac"},
            )
            assert pair_resp.status_code == 200, pair_resp.text
            assert pair_resp.headers.get("cache-control") == "no-store"
            paired = pair_resp.json()
            assert paired["extension_id"] == "seraph.openclaw-device-bridge"
            assert paired["reference"] == "connectors/nodes/device.yaml"
            assert paired["device_id"].startswith("mac-")
            assert paired["pairing_id"].startswith("pairing-")
            assert paired["label"] == "Pawel Mac"
            assert paired["revoked"] is False
            credential = paired["credential"]
            assert isinstance(credential, str) and len(credential) >= 16

            listed = await op1_client.get("/api/nodes/pairings/desktop-daemon")
            assert listed.status_code == 200
            assert listed.headers.get("cache-control") == "no-store"
            listed_items = listed.json()["pairings"]
            assert len(listed_items) == 1
            assert listed_items[0]["device_id"] == paired["device_id"]
            assert listed_items[0]["pairing_id"] == paired["pairing_id"]
            assert "credential" not in listed_items[0]

        daemon_transport = httpx.ASGITransport(app=app, client=("100.64.1.10", 51234))
        daemon_headers = {
            "Authorization": f"Bearer {credential}",
            "X-Seraph-Node-Device": paired["device_id"],
            "X-Seraph-Node-Pairing": paired["pairing_id"],
            "X-Seraph-Daemon-Id": WORKER,
        }
        async with httpx.AsyncClient(transport=daemon_transport, base_url=TS_ORIGIN) as daemon:
            ctx = await daemon.post(
                "/api/observer/context",
                headers=daemon_headers,
                json={"active_window": "Terminal — zsh", "user_present": True},
            )
            assert ctx.status_code == 200, ctx.text

        # Another operator cannot see, hijack, or revoke operator1's pairing.
        async with httpx.AsyncClient(transport=loopback_transport, base_url="https://test") as op2_client:
            op2_client.cookies.set(settings.operator_auth_cookie_name, token2)
            op2_list = await op2_client.get("/api/nodes/pairings/desktop-daemon")
            assert op2_list.status_code == 200
            assert op2_list.json() == {"pairings": []}
            op2_pair = await op2_client.post(
                "/api/nodes/pairings/desktop-daemon",
                headers={"Origin": "https://test"},
                json={},
            )
            assert op2_pair.status_code == 200, op2_pair.text
            op2_paired = op2_pair.json()
            assert op2_paired["device_id"] != paired["device_id"]
            assert op2_paired["pairing_id"] != paired["pairing_id"]
            op2_list_after = await op2_client.get("/api/nodes/pairings/desktop-daemon")
            assert op2_list_after.status_code == 200
            assert [item["pairing_id"] for item in op2_list_after.json()["pairings"]] == [op2_paired["pairing_id"]]
            op2_revoke = await op2_client.post(
                "/api/nodes/pairings/desktop-daemon/revoke",
                headers={"Origin": "https://test"},
                json={"pairing_id": paired["pairing_id"]},
            )
            assert op2_revoke.status_code == 404
        async with httpx.AsyncClient(transport=daemon_transport, base_url=TS_ORIGIN) as daemon:
            ctx_after = await daemon.post(
                "/api/observer/context",
                headers=daemon_headers,
                json={"active_window": "Terminal — zsh", "user_present": True},
            )
            assert ctx_after.status_code == 200, ctx_after.text

        # Coach phone credential cannot list, create, or revoke desktop pairings.
        phone_pairing_id = "pairing-fedcba9876543210fedcba9876543210"
        phone_device_id = "phone-fedcba9876543210fedcba9876543210"
        payload = load_extension_state_payload()
        _, phone_secret, _ = await create_pairing(
            payload,
            extension_id="seraph.coach-phone",
            reference=f"coach-phone/{phone_pairing_id}",
            name=phone_pairing_id,
            device_id=phone_device_id,
            pairing_id=phone_pairing_id,
            owner_principal_id=operator1.principal.principal_id,
            label="Test iPhone",
            capability_scope="coach.use",
            data_purpose="coach_private",
            policy=NodePairingPolicy(allowed_capabilities=("coach.use",), allowed_data_purposes=("coach_private",)),
            expected_revision=int(payload.get("revision") or 0),
        )
        phone_headers = {
            "x-seraph-coach-pairing": phone_pairing_id,
            "authorization": f"Bearer {phone_secret}",
        }
        async with httpx.AsyncClient(transport=daemon_transport, base_url=TS_ORIGIN) as phone_client:
            assert (await phone_client.get("/api/nodes/pairings/desktop-daemon", headers=phone_headers)).status_code == 403
            assert (
                await phone_client.post(
                    "/api/nodes/pairings/desktop-daemon",
                    headers={**phone_headers, "Origin": TS_ORIGIN},
                    json={},
                )
            ).status_code == 403
            assert (
                await phone_client.post(
                    "/api/nodes/pairings/desktop-daemon/revoke",
                    headers={**phone_headers, "Origin": TS_ORIGIN},
                    json={"pairing_id": paired["pairing_id"]},
                )
            ).status_code == 403

        # Revoking with a mismatched pairing_id fails closed; revoking the active pairing blocks further daemon uploads.
        async with httpx.AsyncClient(transport=loopback_transport, base_url="https://test") as op1_client:
            op1_client.cookies.set(settings.operator_auth_cookie_name, token1)
            wrong_revoke = await op1_client.post(
                "/api/nodes/pairings/desktop-daemon/revoke",
                headers={"Origin": "https://test"},
                json={"pairing_id": "pairing-doesnotexist"},
            )
            assert wrong_revoke.status_code == 404

            # Pairing a second desktop node adds a distinct keyed pairing alongside the first;
            # revoking the first invalidates only the revoked pairing.
            re_pair = await op1_client.post(
                "/api/nodes/pairings/desktop-daemon",
                headers={"Origin": "https://test"},
                json={"label": "Pawel Mac Pro"},
            )
            assert re_pair.status_code == 200, re_pair.text
            re_paired = re_pair.json()
            assert re_paired["pairing_id"] != paired["pairing_id"]
            assert re_paired["device_id"] != paired["device_id"]

            revoke_first = await op1_client.post(
                "/api/nodes/pairings/desktop-daemon/revoke",
                headers={"Origin": "https://test"},
                json={"pairing_id": paired["pairing_id"]},
            )
            assert revoke_first.status_code == 200, revoke_first.text

        async with httpx.AsyncClient(transport=daemon_transport, base_url=TS_ORIGIN) as daemon:
            old_cred_resp = await daemon.post(
                "/api/observer/context",
                headers=daemon_headers,
                json={"active_window": "Terminal — zsh", "user_present": True},
            )
            assert old_cred_resp.status_code in {401, 403}

        new_daemon_headers = {
            "Authorization": f"Bearer {re_paired['credential']}",
            "X-Seraph-Node-Device": re_paired["device_id"],
            "X-Seraph-Node-Pairing": re_paired["pairing_id"],
            "X-Seraph-Daemon-Id": WORKER,
        }
        async with httpx.AsyncClient(transport=daemon_transport, base_url=TS_ORIGIN) as daemon:
            ctx2 = await daemon.post(
                "/api/observer/context",
                headers=new_daemon_headers,
                json={"active_window": "Terminal — zsh", "user_present": True},
            )
            assert ctx2.status_code == 200, ctx2.text

        async with httpx.AsyncClient(transport=loopback_transport, base_url="https://test") as op1_client:
            op1_client.cookies.set(settings.operator_auth_cookie_name, token1)
            from src.extensions.state import ExtensionStateRevisionConflict

            with monkeypatch.context() as mp:
                def _conflict(*_args, **_kwargs):
                    raise ExtensionStateRevisionConflict(expected=1, actual=2)

                mp.setattr(nodes, "save_extension_state_payload", _conflict)
                conflict = await op1_client.post(
                    "/api/nodes/pairings/desktop-daemon/revoke",
                    headers={"Origin": "https://test"},
                    json={"pairing_id": re_paired["pairing_id"]},
                )
                assert conflict.status_code == 409

            revoked = await op1_client.post(
                "/api/nodes/pairings/desktop-daemon/revoke",
                headers={"Origin": "https://test"},
                json={"pairing_id": re_paired["pairing_id"]},
            )
            assert revoked.status_code == 200, revoked.text
            assert revoked.headers.get("cache-control") == "no-store"
            assert revoked.json()["revoked"] is True
            after_list = await op1_client.get("/api/nodes/pairings/desktop-daemon")
            assert after_list.status_code == 200
            assert after_list.json() == {"pairings": []}

        async with httpx.AsyncClient(transport=daemon_transport, base_url=TS_ORIGIN) as daemon:
            blocked = await daemon.post(
                "/api/observer/context",
                headers=new_daemon_headers,
                json={"active_window": "Terminal — zsh", "user_present": True},
            )
            assert blocked.status_code == 403
    finally:
        local_capture_upload.upload_rate_limiter.reset()

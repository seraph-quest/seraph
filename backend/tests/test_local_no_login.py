"""Opt-in local single-operator mode without login (#1161).

Refusal cases, the per-request loopback/Host/Origin boundary, the persisted
local operator root, and a cockpit/chat/WebSocket journey.  No provider is
contacted: chat uses the intercepted direct-local stubs.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from contextlib import ExitStack, asynccontextmanager, suppress
from unittest.mock import AsyncMock, patch

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel
from starlette.testclient import TestClient

import src.db.engine as db_engine
import src.db.models  # noqa: F401
from config.settings import settings
from src.auth.middleware import (
    _is_localhost_subdomain,
    authenticate_websocket,
    validate_request_boundary,
)
from src.auth.service import (
    LOCAL_ROOT_TOKEN_MARKER,
    AuthFailure,
    auth_mode_status,
    authenticate_local_operator,
    authenticate_principal,
    authenticate_session,
    local_bind_error,
    local_no_login_active,
    reconcile_local_operator_root,
    validate_auth_configuration,
)
from src.db.models import AuditEvent, OperatorIdentity, OperatorSession
from src.security.trust_contract import AuthorityGrant, PrincipalType
from src.utils.background import drain_tracked_tasks
from tests.support.http_clients import forbidden_async_client


ORIGIN = "http://127.0.0.1:3001"
HOST = "127.0.0.1:8004"
BASE_URL = f"http://{HOST}"


def _enable_local_mode(monkeypatch) -> None:
    monkeypatch.setattr(settings, "deployment_environment", "development")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_local_no_login", True)
    monkeypatch.setattr(settings, "backend_bind_host", "127.0.0.1")
    # "test" is a configured but non-loopback name: local mode must still
    # refuse it at request time.
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "localhost,127.0.0.1,test")
    monkeypatch.setattr(
        settings, "operator_auth_allowed_origins", "http://127.0.0.1:3001,http://localhost:3001",
    )
    monkeypatch.setattr(settings, "vault_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr("sys.argv", ["uvicorn", "src.app:create_app", "--factory", "--host", "127.0.0.1"])
    for name in (
        "UVICORN_HOST", "UVICORN_WORKERS", "WEB_CONCURRENCY", "FORWARDED_ALLOW_IPS",
        "GUNICORN_CMD_ARGS", "SERVER_SOFTWARE",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def local_mode(monkeypatch):
    _enable_local_mode(monkeypatch)
    yield


@asynccontextmanager
async def _client(app, peer: str = "127.0.0.1"):
    transport = ASGITransport(app=app, client=(peer, 51000))
    async with AsyncClient(transport=transport, base_url=BASE_URL) as client:
        yield client


# ── Startup refusal ─────────────────────────────────────────────────────


def test_valid_local_configuration_is_accepted(local_mode):
    validate_auth_configuration()
    assert local_no_login_active() is True
    assert auth_mode_status() == {"mode": "local_no_login", "local_no_login": True, "login_required": False}


@pytest.mark.parametrize("environment", ["production", "prod", "test", "staging", ""])
def test_refuses_outside_development(local_mode, monkeypatch, environment):
    monkeypatch.setattr(settings, "deployment_environment", environment)
    if environment in {"production", "prod"}:
        # Production already refuses a missing credential first.
        with pytest.raises(RuntimeError):
            validate_auth_configuration()
    else:
        with pytest.raises(RuntimeError, match="DEPLOYMENT_ENVIRONMENT=development"):
            validate_auth_configuration()
    assert local_no_login_active() is False


def test_refuses_test_bypass_combination(local_mode, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", True)
    with pytest.raises(RuntimeError):
        validate_auth_configuration()


@pytest.mark.parametrize("field", ["operator_auth_secret", "operator_auth_secret_hash"])
def test_refuses_with_configured_credential(local_mode, monkeypatch, field):
    monkeypatch.setattr(settings, field, "pbkdf2_sha256$600000$x$y" if field.endswith("hash") else "pw")
    with pytest.raises(RuntimeError, match="cannot be combined"):
        validate_auth_configuration()
    # A configured credential always wins: the mode is never active.
    assert local_no_login_active() is False


@pytest.mark.parametrize("bind_host", ["", "0.0.0.0", "::", "192.168.1.20", "seraph.lan"])
def test_refuses_non_loopback_configured_bind(local_mode, monkeypatch, bind_host):
    monkeypatch.setattr(settings, "backend_bind_host", bind_host)
    with pytest.raises(RuntimeError, match="BACKEND_BIND_HOST|loopback bind"):
        validate_auth_configuration()


@pytest.mark.parametrize(
    "argv",
    [
        ["uvicorn", "src.app:create_app", "--host", "0.0.0.0"],
        ["uvicorn", "src.app:create_app", "--host=10.0.0.4"],
        ["uvicorn", "src.app:create_app", "--fd", "3"],
        ["uvicorn", "src.app:create_app", "--uds=/run/seraph.sock"],
    ],
)
def test_refuses_non_loopback_process_bind(local_mode, monkeypatch, argv):
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(RuntimeError, match="loopback bind|--fd/--uds"):
        validate_auth_configuration()


def test_loopback_peer_forms():
    from src.auth.middleware import local_peer_error

    for peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        assert local_peer_error(peer) is None
    for peer in (None, "", "testclient", "10.0.0.2", "::ffff:10.0.0.2", "0.0.0.0"):
        assert local_peer_error(peer) == "local_peer_forbidden"


UVICORN_MAIN = "/venv/lib/python3.12/site-packages/uvicorn/__main__.py"


@pytest.mark.parametrize(
    ("argv", "environ", "message"),
    [
        # A uvicorn.run(host="0.0.0.0") script, such as the removed backend/main.py, has argv ["main.py"].
        (["main.py"], {}, "uvicorn command line"),
        (["python", "-c", "import uvicorn; uvicorn.run(app, host='0.0.0.0')"], {}, "uvicorn command line"),
        # A host only from UVICORN_HOST, or none at all, is not verifiable.
        (["uvicorn", "src.app:create_app", "--factory"], {"UVICORN_HOST": "0.0.0.0"}, "explicit loopback --host"),
        (["uvicorn", "src.app:create_app", "--factory"], {}, "explicit loopback --host"),
        (["uvicorn", "src.app:create_app", "--host", "127.0.0.1"], {"UVICORN_HOST": "0.0.0.0"}, "UVICORN_HOST"),
        # gunicorn -b binds are invisible to this process.
        (["/venv/bin/gunicorn", "-k", "uvicorn.workers.UvicornWorker", "-b", "0.0.0.0:8003"], {}, "gunicorn"),
        (["uvicorn", "src.app:create_app", "--host", "127.0.0.1"], {"GUNICORN_CMD_ARGS": "-b 0.0.0.0:8003"}, "gunicorn"),
        (["uvicorn", "src.app:create_app", "--host", "127.0.0.1"], {"SERVER_SOFTWARE": "gunicorn/22.0.0"}, "gunicorn"),
        # Multiple workers.
        (["uvicorn", "src.app:create_app", "--host", "127.0.0.1", "--workers", "2"], {}, "single backend worker"),
        (["uvicorn", "src.app:create_app", "--host", "127.0.0.1"], {"WEB_CONCURRENCY": "4"}, "single backend worker"),
        # Proxy trust beyond loopback lets remote clients claim a loopback peer.
        (["uvicorn", "src.app:create_app", "--host", "127.0.0.1", "--forwarded-allow-ips", "*"], {}, "FORWARDED_ALLOW_IPS"),
        (["uvicorn", "src.app:create_app", "--host", "127.0.0.1"], {"FORWARDED_ALLOW_IPS": "*"}, "FORWARDED_ALLOW_IPS"),
        (["uvicorn", "src.app:create_app", "--host", "127.0.0.1"], {"FORWARDED_ALLOW_IPS": "127.0.0.1,10.0.0.0/8"}, "FORWARDED_ALLOW_IPS"),
    ],
)
def test_refuses_unverifiable_or_widened_launch(local_mode, argv, environ, message):
    error = local_bind_error(argv, environ)
    assert error is not None and message in error


@pytest.mark.parametrize(
    ("argv", "environ"),
    [
        ([UVICORN_MAIN, "src.app:create_app", "--factory", "--host", "127.0.0.1", "--port", "8004"], {}),
        (["/venv/bin/uvicorn", "src.app:create_app", "--host=::1", "--workers=1"], {"UVICORN_HOST": "127.0.0.1"}),
        (["uvicorn", "src.app:create_app", "--host", "localhost"], {"FORWARDED_ALLOW_IPS": "127.0.0.1,::1"}),
    ],
)
def test_managed_style_uvicorn_launch_is_accepted(local_mode, argv, environ):
    assert local_bind_error(argv, environ) is None


def test_main_py_entrypoint_is_refused(local_mode, monkeypatch):
    monkeypatch.setattr("sys.argv", ["main.py"])
    with pytest.raises(RuntimeError, match="uvicorn command line"):
        validate_auth_configuration()


@pytest.mark.parametrize("bind_host", ["127.0.0.1", "localhost", "::1", "[::1]", "127.0.0.2"])
def test_loopback_bind_forms_are_accepted(local_mode, monkeypatch, bind_host):
    monkeypatch.setattr(settings, "backend_bind_host", bind_host)
    assert local_bind_error(["uvicorn", "--host", "127.0.0.1"], {}) is None


def test_refuses_without_loopback_origin(local_mode, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", "https://seraph.example")
    with pytest.raises(RuntimeError, match="loopback origin"):
        validate_auth_configuration()


def test_refuses_without_loopback_host(local_mode, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "seraph.lan")
    with pytest.raises(RuntimeError, match="loopback host"):
        validate_auth_configuration()


def test_default_off_keeps_unconfigured_fail_closed(monkeypatch):
    monkeypatch.setattr(settings, "deployment_environment", "development")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_local_no_login", False)
    validate_auth_configuration()
    assert local_no_login_active() is False
    assert auth_mode_status()["mode"] == "unconfigured"


def test_create_app_refuses_invalid_local_configuration(local_mode, monkeypatch):
    from tests.support.application import serving_app
    monkeypatch.setattr(settings, "backend_bind_host", "0.0.0.0")
    with pytest.raises(RuntimeError, match="loopback bind"):
        serving_app()


# ── Per-request boundary ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_non_loopback_peer_is_refused_before_endpoint(local_mode, app, async_db):
    async with _client(app, peer="192.168.1.30") as client:
        response = await client.get("/api/auth/session")
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "local_peer_forbidden"
    async with async_db() as db:
        assert (await db.execute(select(OperatorSession))).scalars().all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["evil.example", "test", "seraph.lan:8004", "127.0.0.1.nip.io"])
async def test_disallowed_or_non_loopback_host_is_refused(local_mode, app, async_db, host):
    async with _client(app) as client:
        response = await client.get("/api/auth/session", headers={"host": host})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "origin_forbidden"


@pytest.mark.asyncio
async def test_mutation_requires_allowed_loopback_origin(local_mode, app, async_db):
    async with _client(app) as client:
        missing = await client.post("/api/sessions", json={})
        foreign = await client.post("/api/sessions", json={}, headers={"origin": "https://evil.example"})
        rebinding = await client.post("/api/sessions", json={}, headers={"origin": "http://evil.example:3001"})
        foreign_get = await client.get("/api/auth/session", headers={"origin": "https://evil.example"})
    assert missing.status_code == 403
    assert missing.json()["detail"]["code"] == "mutation_origin_required"
    for response in (foreign, rebinding, foreign_get):
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "origin_forbidden"


@pytest.mark.asyncio
async def test_daemon_context_post_needs_paired_credential_not_origin(local_mode, app, async_db, monkeypatch):
    """#1248: the daemon's no-Origin context post reaches the paired-edge
    credential check instead of ``mutation_origin_required``; the browser
    path keeps the Origin rule and the local operator."""
    from src.observer.manager import ContextManager

    manager = ContextManager()
    monkeypatch.setattr("src.api.observer.context_manager", manager)
    body = {"active_window": "Code — main.py"}
    async with _client(app) as client:
        native = await client.post("/api/observer/context", json=body)
        native_cookie = await client.post("/api/observer/context", json=body, headers={"cookie": "seraph_session=x"})
        foreign = await client.post("/api/observer/context", json=body, headers={"origin": "https://evil.example"})
        bad_host = await client.post("/api/observer/context", json=body, headers={"host": "evil.example"})
        assert manager.get_context().active_window is None
        browser = await client.post("/api/observer/context", json=body, headers={"origin": ORIGIN})
    async with _client(app, peer="192.168.1.30") as lan_client:
        lan = await lan_client.post("/api/observer/context", json=body)
    assert native.status_code == 401
    assert native.json()["detail"]["code"] == "authentication_required"
    assert native_cookie.status_code == 403
    assert native_cookie.json()["detail"]["code"] == "mutation_origin_required"
    for response in (foreign, bad_host):
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "origin_forbidden"
    assert lan.status_code == 403
    assert lan.json()["detail"]["code"] == "local_peer_forbidden"
    assert browser.status_code == 200, browser.text
    assert manager.get_context().active_window == "Code — main.py"


@pytest.mark.asyncio
async def test_paired_daemon_context_post_is_accepted_in_local_mode(local_mode, app, async_db, monkeypatch, tmp_path):
    """#1248 repro environment: a paired daemon's no-Origin context post is
    accepted on its credential, and refused once the pairing is revoked."""
    from src.observer.manager import ContextManager
    from tests.test_observer_local_capture_upload import _write_edge_extension

    workspace = tmp_path / "workspace"
    _write_edge_extension(workspace)
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    manager = ContextManager()
    monkeypatch.setattr("src.api.observer.context_manager", manager)
    adapter = {"extension_id": "seraph.openclaw-device-bridge", "reference": "connectors/nodes/device.yaml"}
    async with _client(app) as client:
        pair = await client.post(
            "/api/nodes/pairings/pair",
            headers={"origin": ORIGIN},
            json={**adapter, "device_id": "mac-local-1", "pairing_id": "pair-local-1", "label": "Local daemon"},
        )
        assert pair.status_code == 200, pair.text
        daemon_headers = {
            "authorization": f"Bearer {pair.json()['credential']}",
            "x-seraph-node-device": "mac-local-1",
            "x-seraph-node-pairing": "pair-local-1",
        }
        accepted = await client.post("/api/observer/context", json={"active_window": "Code"}, headers=daemon_headers)
        revoke = await client.post(
            "/api/nodes/pairings/revoke", headers={"origin": ORIGIN}, json={**adapter, "reason": "lost"}
        )
        refused = await client.post("/api/observer/context", json={"active_window": "Later"}, headers=daemon_headers)
    assert accepted.status_code == 200, accepted.text
    assert revoke.status_code == 200, revoke.text
    assert refused.status_code in {401, 403}, refused.text
    assert manager.get_context().active_window == "Code"


# ── Daemon notification receipts (#1258) ──────────────────────────────

_EDGE_ADAPTER = {"extension_id": "seraph.openclaw-device-bridge", "reference": "connectors/nodes/device.yaml"}
_RECEIPT_WORKER = "daemon-local-1"


@asynccontextmanager
async def _paired_daemon(app, monkeypatch, tmp_path):
    """Local mode with a paired daemon; yields the client and its headers."""
    from tests.test_observer_local_capture_upload import _write_edge_extension

    workspace = tmp_path / "workspace"
    _write_edge_extension(workspace)
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))
    async with _client(app) as client:
        pair = await client.post(
            "/api/nodes/pairings/pair",
            headers={"origin": ORIGIN},
            json={**_EDGE_ADAPTER, "device_id": "mac-local-1", "pairing_id": "pair-local-1", "label": "Local daemon"},
        )
        assert pair.status_code == 200, pair.text
        yield client, {
            "authorization": f"Bearer {pair.json()['credential']}",
            "x-seraph-node-device": "mac-local-1",
            "x-seraph-node-pairing": "pair-local-1",
            "x-seraph-daemon-id": _RECEIPT_WORKER,
        }


async def _claim(client, body: str) -> tuple[str, int]:
    from src.observer.native_notification_queue import native_notification_queue

    notification = await native_notification_queue.enqueue(
        intervention_id=None, title="Seraph", body=body, intervention_type="advisory", urgency=3,
    )
    poll = await client.get(
        "/api/observer/notifications/next",
        params={"worker_id": _RECEIPT_WORKER},
        headers={"x-seraph-daemon-id": _RECEIPT_WORKER},
    )
    assert poll.status_code == 200, poll.text
    claimed = poll.json()["notification"]
    assert claimed["id"] == notification.id
    return notification.id, claimed["fencing_token"]


def _receipt(fence: int, **extra) -> dict[str, object]:
    return {"worker_id": _RECEIPT_WORKER, "fencing_token": fence, **extra}


@pytest.mark.asyncio
async def test_paired_daemon_notification_receipts_succeed_without_origin(local_mode, app, async_db, monkeypatch, tmp_path):
    """#1258: the daemon's no-Origin ack, fail and display-attempted posts are
    accepted on the paired credential instead of ``mutation_origin_required``."""
    from src.observer.native_notification_queue import native_notification_queue

    async with _paired_daemon(app, monkeypatch, tmp_path) as (client, daemon_headers):
        shown_id, shown_fence = await _claim(client, "shown")
        attempted = await client.post(
            f"/api/observer/notifications/{shown_id}/display-attempted",
            json=_receipt(shown_fence), headers=daemon_headers,
        )
        acked = await client.post(
            f"/api/observer/notifications/{shown_id}/ack", json=_receipt(shown_fence), headers=daemon_headers,
        )
        failed_id, failed_fence = await _claim(client, "failed")
        failed_attempt = await client.post(
            f"/api/observer/notifications/{failed_id}/display-attempted",
            json=_receipt(failed_fence), headers=daemon_headers,
        )
        failed = await client.post(
            f"/api/observer/notifications/{failed_id}/fail",
            json=_receipt(failed_fence, reason="display_failed"), headers=daemon_headers,
        )
    assert attempted.status_code == 200, attempted.text
    assert attempted.json() == {"display_attempted": True}
    assert acked.status_code == 200, acked.text
    assert acked.json() == {"acked": True}
    assert failed_attempt.json() == {"display_attempted": True}, failed_attempt.text
    assert failed.status_code == 200, failed.text
    assert failed.json() == {"failed": True}
    assert (await native_notification_queue.get(shown_id)).delivery_status == "delivered"
    assert (await native_notification_queue.get(failed_id)).delivery_status == "unknown"
    assert await native_notification_queue.count() == 0


@pytest.mark.asyncio
async def test_daemon_notification_receipts_refuse_missing_or_wrong_credential(local_mode, app, async_db, monkeypatch, tmp_path):
    from src.observer.native_notification_queue import native_notification_queue

    async with _paired_daemon(app, monkeypatch, tmp_path) as (client, daemon_headers):
        notification_id, fence = await _claim(client, "guarded")
        no_credential = {"x-seraph-daemon-id": _RECEIPT_WORKER}
        identity_only = {k: v for k, v in daemon_headers.items() if k != "authorization"}
        wrong = {**daemon_headers, "authorization": "Bearer not-the-credential"}
        wrong_device = {**daemon_headers, "x-seraph-node-device": "other-device"}
        wrong_worker = {**daemon_headers, "x-seraph-daemon-id": "other-daemon"}
        refused = {}
        for action in ("display-attempted", "ack", "fail"):
            url = f"/api/observer/notifications/{notification_id}/{action}"
            refused[action] = [
                await client.post(url, json=_receipt(fence), headers=headers)
                for headers in (no_credential, identity_only, wrong, wrong_device, wrong_worker)
            ]
        # Authentication precedes the body: an unauthenticated malformed body
        # is refused as unauthenticated; once authenticated it is a 422.
        url = f"/api/observer/notifications/{notification_id}/ack"
        malformed_unauthenticated = await client.post(url, content=b"{not json", headers=no_credential)
        malformed = await client.post(url, content=b"{not json", headers=daemon_headers)
        oversized = await client.post(
            url, json=_receipt(fence, padding="x" * 5000), headers=daemon_headers,
        )
        revoke = await client.post(
            "/api/nodes/pairings/revoke", headers={"origin": ORIGIN}, json={**_EDGE_ADAPTER, "reason": "lost"}
        )
        revoked = await client.post(url, json=_receipt(fence), headers=daemon_headers)
    for action, responses in refused.items():
        missing, identity, bad, bad_device, bad_worker = responses
        for response in (missing, identity):
            assert response.status_code == 401, (action, response.text)
            assert response.json()["detail"]["code"] == "authentication_required"
        assert bad.status_code == 401, (action, bad.text)
        assert bad_device.status_code == 403, (action, bad_device.text)
        assert bad_device.json()["detail"]["code"] == "pairing_identity_mismatch"
        assert bad_worker.status_code == 401, (action, bad_worker.text)
    assert malformed_unauthenticated.status_code == 401
    assert malformed.status_code == 422
    assert malformed.json()["detail"]["code"] == "invalid_notification_receipt"
    assert oversized.status_code == 413
    assert oversized.json()["detail"]["code"] == "notification_receipt_too_large"
    assert revoke.status_code == 200, revoke.text
    assert revoked.status_code in {401, 403}, revoked.text
    # No refused receipt moved the claim.
    assert (await native_notification_queue.get(notification_id)).delivery_status == "claimed"


@pytest.mark.asyncio
async def test_daemon_notification_receipt_needs_pairing_owned_by_local_operator(local_mode, app, async_db, monkeypatch, tmp_path):
    from src.api import observer

    async with _paired_daemon(app, monkeypatch, tmp_path) as (client, daemon_headers):
        notification_id, fence = await _claim(client, "owned")
        authenticate = observer._authenticate_paired_daemon

        async def foreign_owner(request):
            uploader, policy = await authenticate(request)
            return {**uploader, "owner_principal_id": "operator:someone-else"}, policy

        monkeypatch.setattr(observer, "_authenticate_paired_daemon", foreign_owner)
        response = await client.post(
            f"/api/observer/notifications/{notification_id}/display-attempted",
            json=_receipt(fence), headers=daemon_headers,
        )
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "pairing_owner_mismatch"


@pytest.mark.asyncio
async def test_other_notification_routes_keep_browser_origin_rule(local_mode, app, async_db, monkeypatch, tmp_path):
    """The receipt exemption is an exact template: no other notification
    route, method or near-miss path gets a no-Origin pass, even with the
    paired credential; a cookie or foreign Origin keeps the browser rule."""
    async with _paired_daemon(app, monkeypatch, tmp_path) as (client, daemon_headers):
        notification_id, fence = await _claim(client, "fenced")
        body = _receipt(fence)
        base = f"/api/observer/notifications/{notification_id}"
        no_origin = {
            path: await client.post(path, json=json_body, headers=daemon_headers)
            for path, json_body in (
                (f"{base}/dismiss", {}),
                ("/api/observer/notifications/dismiss-all", {}),
                ("/api/observer/notifications/test", {}),
                (f"{base}/reconcile", {"action": "retry"}),
                (f"{base}/ack/", body),
                (f"{base}/x/ack", body),
                (f"{base}/acknowledge", body),
                (f"/api/observer/notifications/{notification_id}%2Fx/ack", body),
                (f"/api/observer/notifications/{'a' * 129}/ack", body),
                ("/api/observer/notifications/ack", body),
            )
        }
        put = await client.put(f"{base}/ack", json=body, headers=daemon_headers)
        with_cookie = await client.post(
            f"{base}/ack", json=body, headers={**daemon_headers, "cookie": "seraph_session=x"},
        )
        foreign = await client.post(f"{base}/ack", json=body, headers={**daemon_headers, "origin": "https://evil.example"})
        bad_host = await client.post(f"{base}/ack", json=body, headers={**daemon_headers, "host": "evil.example"})
        # The browser path (allowed Origin, local operator) is unchanged and
        # needs no paired credential.
        browser = await client.post(
            f"{base}/display-attempted", json=body, headers={"origin": ORIGIN, "x-seraph-daemon-id": _RECEIPT_WORKER},
        )
    async with _client(app, peer="192.168.1.30") as lan_client:
        lan = await lan_client.post(f"{base}/ack", json=body, headers=daemon_headers)
    for path, response in no_origin.items():
        assert response.status_code == 403, (path, response.text)
        assert response.json()["detail"]["code"] == "mutation_origin_required", path
    for response in (put, with_cookie):
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "mutation_origin_required"
    for response in (foreign, bad_host):
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "origin_forbidden"
    assert lan.status_code == 403
    assert lan.json()["detail"]["code"] == "local_peer_forbidden"
    assert browser.status_code == 200, browser.text
    assert browser.json() == {"display_attempted": True}


@pytest.mark.parametrize(
    ("path", "matches"),
    [
        ("/api/observer/notifications/0f1e2d3c4b5a/ack", True),
        ("/api/observer/notifications/0f1e2d3c4b5a/fail", True),
        ("/api/observer/notifications/0f1e2d3c4b5a/display-attempted", True),
        ("/api/observer/notifications/0f1e2d3c4b5a/dismiss", False),
        ("/api/observer/notifications/0f1e2d3c4b5a/reconcile", False),
        ("/api/observer/notifications/dismiss-all", False),
        ("/api/observer/notifications/test", False),
        ("/api/observer/notifications/recovery", False),
        ("/api/observer/notifications/ack", False),
        ("/api/observer/notifications//ack", False),
        ("/api/observer/notifications/a/b/ack", False),
        ("/api/observer/notifications/0f1e/ack/", False),
        ("/api/observer/notifications/0f1e/ack\n", False),
        ("/api/observer/notifications/0f.1e/ack", False),
        ("/api/observer/notifications/0f1e/acknowledge", False),
        ("/x/api/observer/notifications/0f1e/ack", False),
        ("/api/observer/notifications/0f1e/display-attempted-x", False),
    ],
)
def test_native_notification_receipt_path_is_an_exact_template(path, matches):
    from src.auth.middleware import _is_native_notification_receipt_path

    assert _is_native_notification_receipt_path(path) is matches


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {"x-forwarded-for": "192.168.1.9"},
        # A LAN client spoofing a loopback hop before the proxy appends its own.
        {"x-forwarded-for": "127.0.0.1, 192.168.1.9"},
        {"x-real-ip": "10.0.0.7"},
        {"forwarded": 'for="[2001:db8::1]:4711";proto=http'},
        {"forwarded": "for=unknown"},
    ],
)
async def test_non_loopback_forwarded_hop_is_refused(local_mode, app, async_db, headers):
    async with _client(app) as client:
        response = await client.get("/api/auth/session", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "local_peer_forbidden"


@pytest.mark.asyncio
async def test_vite_xfwd_chain_through_uvicorn_proxy_headers(local_mode, app, async_db):
    """The Vite proxy (xfwd) -> uvicorn ProxyHeadersMiddleware -> local check chain."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    proxied = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
    transport = ASGITransport(app=proxied, client=("127.0.0.1", 51000))
    async with AsyncClient(transport=transport, base_url=BASE_URL) as client:
        lan = await client.get("/api/auth/session", headers={"x-forwarded-for": "192.168.1.9"})
        spoofed = await client.get("/api/auth/session", headers={"x-forwarded-for": "127.0.0.1, 192.168.1.9"})
        local = await client.get("/api/auth/session", headers={"x-forwarded-for": "127.0.0.1"})
    assert lan.status_code == 403
    assert spoofed.status_code == 403
    assert local.status_code == 200
    assert local.json()["local_no_login"] is True


@pytest.mark.asyncio
async def test_cross_site_fetch_metadata_is_refused(local_mode, app, async_db):
    async with _client(app) as client:
        cross = await client.get("/api/auth/session", headers={"sec-fetch-site": "cross-site"})
        same = await client.get("/api/auth/session", headers={"sec-fetch-site": "same-origin"})
    assert cross.status_code == 403
    assert cross.json()["detail"]["code"] == "cross_site_forbidden"
    assert same.status_code == 200


def test_configured_non_loopback_origin_is_ignored_in_local_mode(local_mode, monkeypatch):
    monkeypatch.setattr(
        settings, "operator_auth_allowed_origins", "http://127.0.0.1:3001,https://seraph.lan",
    )
    assert validate_request_boundary(host=HOST, origin="https://seraph.lan", method="POST") == "origin_forbidden"
    assert validate_request_boundary(host=HOST, origin=ORIGIN, method="POST") is None


class _FakeWebSocket:
    def __init__(self, *, peer="127.0.0.1", host=HOST, origin: str | None = ORIGIN, extra=None):
        self.client = type("Client", (), {"host": peer, "port": 5})()
        self.headers = {"host": host, **(extra or {})}
        if origin is not None:
            self.headers["origin"] = origin
        self.cookies = {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("socket", "code"),
    [
        (_FakeWebSocket(peer="10.1.2.3"), "local_peer_forbidden"),
        (_FakeWebSocket(host="evil.example"), "origin_forbidden"),
        (_FakeWebSocket(origin=None), "mutation_origin_required"),
        (_FakeWebSocket(origin="https://evil.example"), "origin_forbidden"),
        (_FakeWebSocket(extra={"x-forwarded-for": "192.168.1.9"}), "local_peer_forbidden"),
        (_FakeWebSocket(extra={"sec-fetch-site": "cross-site"}), "cross_site_forbidden"),
    ],
)
async def test_websocket_handshake_refusals(local_mode, async_db, socket, code):
    with pytest.raises(AuthFailure) as excinfo:
        await authenticate_websocket(socket)
    assert excinfo.value.code == code


@pytest.mark.asyncio
async def test_websocket_handshake_resolves_local_root(local_mode, async_db):
    operator = await authenticate_websocket(_FakeWebSocket())
    assert operator.principal.principal_id.startswith("operator:root:")
    assert operator.principal.principal_id != "operator:test-bypass"


# ── Opt-in *.localhost names (RFC 6761) ─────────────────────────────────

FRIENDLY_ORIGIN = "http://seraph.localhost"
FRIENDLY_HOST = "seraph.localhost"
LOOKALIKES = [
    "localhost.evil.com",
    "seraph.localhost.evil.com",
    "evil-localhost",
    "evillocalhost",
    ".localhost",
    "seraph..localhost",
    "-seraph.localhost",
    "seraph_x.localhost",
]


def _list_friendly_name(monkeypatch) -> None:
    monkeypatch.setattr(
        settings, "operator_auth_allowed_hosts", f"localhost,127.0.0.1,test,{FRIENDLY_HOST}",
    )
    monkeypatch.setattr(
        settings,
        "operator_auth_allowed_origins",
        f"http://127.0.0.1:3001,http://localhost:3001,{FRIENDLY_ORIGIN}",
    )


@pytest.mark.parametrize(
    "name", ["seraph.localhost", "SERAPH.LocalHost", "seraph.localhost.", "a.b-c.localhost", "xn--bcher-kva.localhost"],
)
def test_localhost_subdomain_shape_is_accepted(name):
    assert _is_localhost_subdomain(name) is True


@pytest.mark.parametrize("name", [*LOOKALIKES, "localhost", "", None, "seraph.localhost..", "127.0.0.1"])
def test_localhost_subdomain_lookalikes_are_refused(name):
    assert _is_localhost_subdomain(name) is False


def test_defaults_do_not_list_a_localhost_subdomain():
    from config.settings import Settings

    defaults = Settings.model_fields
    assert defaults["operator_auth_allowed_hosts"].default == "localhost,127.0.0.1,test"
    assert defaults["operator_auth_allowed_origins"].default == "http://localhost:3001,http://127.0.0.1:3001"


def test_unlisted_localhost_subdomain_is_refused_with_default_lists(local_mode):
    # The fixture's lists are the shipped loopback defaults: nothing new opens.
    assert validate_request_boundary(host=FRIENDLY_HOST, origin=None, method="GET") == "origin_forbidden"
    assert validate_request_boundary(host=HOST, origin=FRIENDLY_ORIGIN, method="POST") == "origin_forbidden"
    assert validate_request_boundary(host=HOST, origin=FRIENDLY_ORIGIN, method="GET") == "origin_forbidden"


def test_listed_localhost_subdomain_passes_the_boundary(local_mode, monkeypatch):
    _list_friendly_name(monkeypatch)
    assert validate_request_boundary(host=FRIENDLY_HOST, origin=FRIENDLY_ORIGIN, method="POST") is None
    assert validate_request_boundary(host=HOST, origin=FRIENDLY_ORIGIN, method="POST") is None
    assert validate_request_boundary(host=FRIENDLY_HOST, origin=None, method="GET") is None
    # Listing one name never admits another *.localhost name.
    assert validate_request_boundary(host="other.localhost", origin=None, method="GET") == "origin_forbidden"
    assert (
        validate_request_boundary(host=HOST, origin="http://other.localhost", method="POST")
        == "origin_forbidden"
    )
    # An origin is matched exactly: a different port or a trailing dot is a different origin.
    for origin in ("http://seraph.localhost:3001", "http://seraph.localhost.", "https://seraph.localhost"):
        assert validate_request_boundary(host=HOST, origin=origin, method="POST") == "origin_forbidden"


@pytest.mark.parametrize("name", LOOKALIKES)
def test_listed_lookalike_names_stay_refused(local_mode, monkeypatch, name):
    """Even an operator who lists a lookalike gets no no-login authority for it."""
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", f"localhost,127.0.0.1,{name}")
    monkeypatch.setattr(
        settings, "operator_auth_allowed_origins", f"http://127.0.0.1:3001,http://{name}",
    )
    assert validate_request_boundary(host=HOST, origin=f"http://{name}", method="POST") == "origin_forbidden"
    assert validate_request_boundary(host=HOST, origin=f"http://{name}", method="GET") == "origin_forbidden"
    assert validate_request_boundary(host=name, origin=None, method="GET") == "origin_forbidden"


def test_localhost_subdomain_alone_does_not_satisfy_startup(local_mode, monkeypatch):
    """Startup still needs a plain loopback Host and Origin entry."""
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", FRIENDLY_ORIGIN)
    with pytest.raises(RuntimeError, match="loopback origin"):
        validate_auth_configuration()
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", FRIENDLY_HOST)
    with pytest.raises(RuntimeError, match="loopback host"):
        validate_auth_configuration()


@pytest.mark.asyncio
async def test_listed_localhost_subdomain_is_accepted_over_http(local_mode, monkeypatch, app, async_db):
    _list_friendly_name(monkeypatch)
    friendly = {"host": FRIENDLY_HOST, "origin": FRIENDLY_ORIGIN}
    async with _client(app) as client:
        read = await client.get("/api/auth/session", headers=friendly)
        baseline = await client.post("/api/sessions", json={}, headers={"origin": ORIGIN})
        mutation = await client.post("/api/sessions", json={}, headers=friendly)
        other = await client.post(
            "/api/sessions", json={}, headers={"host": FRIENDLY_HOST, "origin": "http://other.localhost"},
        )
        peer = await client.post("/api/sessions", json={}, headers={**friendly, "x-forwarded-for": "192.168.1.9"})
    assert read.status_code == 200
    assert read.json()["local_no_login"] is True
    # The listed name gets exactly what the plain loopback origin gets.
    assert baseline.status_code != 403
    assert mutation.status_code == baseline.status_code
    assert other.status_code == 403
    assert other.json()["detail"]["code"] == "origin_forbidden"
    # The loopback-peer rule is unchanged for the friendly name.
    assert peer.status_code == 403
    assert peer.json()["detail"]["code"] == "local_peer_forbidden"


@pytest.mark.asyncio
async def test_listed_localhost_subdomain_websocket_handshake(local_mode, monkeypatch, async_db):
    _list_friendly_name(monkeypatch)
    operator = await authenticate_websocket(_FakeWebSocket(host=FRIENDLY_HOST, origin=FRIENDLY_ORIGIN))
    assert operator.principal.principal_id.startswith("operator:root:")
    for socket in (
        _FakeWebSocket(origin="http://other.localhost"),
        _FakeWebSocket(origin="http://seraph.localhost.evil.com"),
        _FakeWebSocket(host="other.localhost", origin=FRIENDLY_ORIGIN),
    ):
        with pytest.raises(AuthFailure) as excinfo:
            await authenticate_websocket(socket)
        assert excinfo.value.code == "origin_forbidden"


@pytest.mark.asyncio
async def test_unlisted_localhost_subdomain_websocket_is_refused(local_mode, async_db):
    with pytest.raises(AuthFailure) as excinfo:
        await authenticate_websocket(_FakeWebSocket(host=FRIENDLY_HOST, origin=FRIENDLY_ORIGIN))
    assert excinfo.value.code == "origin_forbidden"
    with pytest.raises(AuthFailure) as excinfo:
        await authenticate_websocket(_FakeWebSocket(origin=FRIENDLY_ORIGIN))
    assert excinfo.value.code == "origin_forbidden"


# ── Local operator principal ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_local_root_is_a_real_operator_principal(local_mode, async_db):
    operator = await authenticate_local_operator()
    principal = operator.principal
    assert principal.principal_type is PrincipalType.OPERATOR
    assert principal.authenticated is True
    assert principal.principal_id.startswith("operator:root:")
    assert principal.principal_id != "operator:test-bypass"
    assert set(principal.grants) == {
        AuthorityGrant.INGRESS,
        AuthorityGrant.MODEL_INFERENCE,
        AuthorityGrant.CAPABILITY_EXECUTE,
        AuthorityGrant.ARTIFACT_TRANSFER,
    }
    assert operator.ownership_continuity == "stable"
    assert operator.operator_identity_id
    # No bearer credential: the root's current-root proof is the row marker
    # itself, which no presented cookie can hash to (#1175).
    assert operator._token_hash == LOCAL_ROOT_TOKEN_MARKER
    # Durable owner checks and device-principal rechecks see the same root.
    assert (await authenticate_session(operator.session_id)).principal == principal
    assert (await authenticate_principal(principal.principal_id)).session_id == operator.session_id
    async with async_db() as db:
        rows = (await db.execute(select(OperatorSession))).scalars().all()
        assert len(rows) == 1
        assert rows[0].token_hash == LOCAL_ROOT_TOKEN_MARKER
        assert await db.get(OperatorIdentity, operator.operator_identity_id) is not None


@pytest.mark.asyncio
async def test_identity_is_stable_across_restarts(local_mode, async_db):
    first_start = await reconcile_local_operator_root()
    assert first_start["root_created"] is True
    first = await authenticate_local_operator()
    # A restart is a fresh startup reconciliation against the same database.
    second_start = await reconcile_local_operator_root()
    assert second_start["root_created"] is False
    second = await authenticate_local_operator()
    assert second.session_id == first.session_id
    assert second.principal.principal_id == first.principal.principal_id
    assert second.operator_identity_id == first.operator_identity_id
    assert second_start["principal_id"] == first.principal.principal_id


@pytest.mark.asyncio
async def test_root_creation_adopts_a_concurrent_process_winner(local_mode, async_db, monkeypatch):
    from sqlalchemy.exc import IntegrityError
    import src.auth.service as service

    winner = await authenticate_local_operator()

    async def lost_race():
        raise IntegrityError("INSERT operator_sessions", {}, Exception("UNIQUE constraint failed"))

    monkeypatch.setattr(service, "_create_local_root", lost_race)
    adopted, created = await service._ensure_local_root()
    assert created is False
    assert adopted.session_id == winner.session_id


@pytest.mark.asyncio
async def test_concurrent_first_requests_create_one_root(local_mode, async_db):
    operators = await asyncio.gather(*(authenticate_local_operator() for _ in range(5)))
    assert len({operator.session_id for operator in operators}) == 1
    async with async_db() as db:
        assert len((await db.execute(select(OperatorSession))).scalars().all()) == 1


@pytest.mark.asyncio
async def test_root_has_no_authority_once_mode_is_off(local_mode, monkeypatch, async_db):
    operator = await authenticate_local_operator()
    # Switching to password authentication: the local root is inert even
    # before startup reconciliation retires it.
    monkeypatch.setattr(settings, "operator_auth_secret", "correct horse battery staple")
    assert local_no_login_active() is False
    with pytest.raises(AuthFailure, match="session_revoked"):
        await authenticate_session(operator.session_id)
    with pytest.raises(AuthFailure, match="session_revoked"):
        await authenticate_principal(operator.principal.principal_id)
    with pytest.raises(AuthFailure, match="auth_not_configured"):
        await authenticate_local_operator()

    retired = await reconcile_local_operator_root()
    assert retired["local_root_retired"] == operator.session_id
    async with async_db() as db:
        row = await db.get(OperatorSession, operator.session_id)
        assert row.revoked_at is not None
        assert row.token_hash != LOCAL_ROOT_TOKEN_MARKER

    # Re-enabling binds a fresh root to the same live identity, never the
    # revoked root, so earlier work stays discoverable via ownership recovery.
    monkeypatch.setattr(settings, "operator_auth_secret", "")
    replacement = await authenticate_local_operator()
    assert replacement.session_id != operator.session_id
    assert replacement.operator_identity_id == operator.operator_identity_id


@pytest.mark.asyncio
async def test_journal_and_receipt_keys_are_vault_derived(local_mode, monkeypatch):
    from src.conversation.identity import _attachment_receipt_key
    from src.extensions.capability_execution import CapabilityJournalError, _journal_mac_secret

    monkeypatch.setattr(settings, "capability_journal_secret", "")
    monkeypatch.setattr(settings, "capability_journal_secret_hash", "")
    first = _journal_mac_secret()
    assert first == _journal_mac_secret()
    assert len(first) == 64
    receipt_key = _attachment_receipt_key()
    assert len(receipt_key) == 32
    # Rotating the vault key changes the derived MAC root: it is keyed off
    # the vault, not off any password hash.
    monkeypatch.setattr(settings, "vault_encryption_key", Fernet.generate_key().decode())
    assert _journal_mac_secret() != first

    # Outside the mode the existing fail-closed behaviour is unchanged.
    monkeypatch.setattr(settings, "operator_auth_local_no_login", False)
    with pytest.raises(CapabilityJournalError, match="MAC key unavailable"):
        _journal_mac_secret()


# ── HTTP journey ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cockpit_session_and_credential_routes(local_mode, app, async_db):
    async with _client(app) as client:
        session = await client.get("/api/auth/session")
        again = await client.get("/api/auth/session")
        login = await client.post("/api/auth/login", json={"password": "x"}, headers={"origin": ORIGIN})
        refresh = await client.post("/api/auth/refresh", headers={"origin": ORIGIN})
        logout = await client.post("/api/auth/logout", headers={"origin": ORIGIN})
        enroll = await client.post("/api/auth/ownership/enroll", headers={"origin": ORIGIN})
        revoke = await client.post("/api/auth/ownership/revoke", headers={"origin": ORIGIN})
    assert session.status_code == 200
    payload = session.json()
    assert payload["authenticated"] is True
    assert payload["auth_mode"] == "local_no_login"
    assert payload["local_no_login"] is True
    assert payload["principal_id"].startswith("operator:root:")
    assert payload["ownership_continuity"] == "stable"
    assert payload["operator_identity_id"]
    assert again.json()["session_id"] == payload["session_id"]
    assert "set-cookie" not in session.headers
    for response in (login, refresh, logout, enroll, revoke):
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "local_no_login_active"
    # The root survives the refused revoke.
    assert (await authenticate_local_operator()).session_id == payload["session_id"]


# Owner-scoped cockpit reads recheck "this exact root is still current"
# through ``ownership._current_root``; before #1175 the local root carried no
# root proof and these answered 500 ``session_revoked``.
_OWNER_SCOPED_READS = [
    "/api/goals",
    "/api/goals/tree",
    "/api/goals/dashboard",
    "/api/work-board/tasks",
    "/api/capabilities/routines",
    "/api/memory/records",
    "/api/auth/ownership/recovery",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _OWNER_SCOPED_READS)
async def test_owner_scoped_reads_resolve_the_local_root(local_mode, app, async_db, path):
    async with _client(app) as client:
        response = await client.get(path, headers={"origin": ORIGIN})
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_local_goal_is_owned_and_listed_under_the_local_root(local_mode, app, async_db):
    async with _client(app) as client:
        created = await client.post("/api/goals", json={"title": "Local goal"}, headers={"origin": ORIGIN})
        tree = await client.get("/api/goals/tree", headers={"origin": ORIGIN})
    assert created.status_code in {200, 201}, created.text
    assert tree.status_code == 200, tree.text
    assert created.json()["id"] in tree.text
    operator = await authenticate_local_operator()
    from src.db.models import Goal

    async with async_db() as db:
        goal = await db.get(Goal, created.json()["id"])
        assert goal.owner_principal_id == operator.principal.principal_id
        assert goal.owner_session_id == operator.session_id


@pytest.mark.asyncio
async def test_local_root_proof_matches_only_the_current_local_root(local_mode, monkeypatch, async_db):
    from src.auth.ownership import _current_root
    from src.memory.procedure_recommendations import assert_current_root
    from src.work_board.repository import BoardError

    operator = await authenticate_local_operator()
    async with async_db() as db:
        root = await _current_root(db, operator)
        assert root.id == operator.session_id
        assert (await assert_current_root(db, operator)).id == operator.session_id

    # Mode off: the same context is no longer a current root, even before
    # startup reconciliation retires the row.
    monkeypatch.setattr(settings, "operator_auth_secret", "correct horse battery staple")
    async with async_db() as db:
        with pytest.raises(AuthFailure, match="session_revoked"):
            await _current_root(db, operator)
        with pytest.raises(BoardError):
            await assert_current_root(db, operator)

    # Retired and re-enabled: the old context never matches the new root.
    await reconcile_local_operator_root()
    monkeypatch.setattr(settings, "operator_auth_secret", "")
    replacement = await authenticate_local_operator()
    async with async_db() as db:
        with pytest.raises(AuthFailure, match="session_revoked"):
            await _current_root(db, operator)
        assert (await _current_root(db, replacement)).id == replacement.session_id


@pytest.mark.asyncio
async def test_every_current_root_fence_refuses_a_stale_local_operator(local_mode, monkeypatch, async_db):
    """Mode switched off at runtime: each fence refuses the old context (#1175)."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from src.auth.ownership import _current_root
    from src.memory.evidence_execution import _current_operator
    from src.memory.procedure_recommendations import assert_current_root
    from src.operator.home_projection import HomeProjection
    from src.work_board.contracts import WorkBoardOwner
    from src.work_board.documents import current_source_root
    from src.work_board.repository import BoardError
    from src.workflows.specialist_partial import authenticate_partial_owner

    operator = await authenticate_local_operator()
    owner = WorkBoardOwner(principal_id=operator.principal.principal_id, session_id=operator.session_id)
    task = SimpleNamespace(owner_session_id=operator.session_id, owner_principal_id=operator.principal.principal_id)

    async def check_all(expect_ok: bool):
        fences = [
            ("ownership._current_root", lambda db: _current_root(db, operator), AuthFailure),
            ("assert_current_root", lambda db: assert_current_root(db, operator), BoardError),
            ("evidence _current_operator", lambda db: _current_operator(db, owner, operator), BoardError),
            ("current_source_root", lambda db: current_source_root(db, owner, None), BoardError),
            ("specialist partial owner", lambda db: authenticate_partial_owner(db, task, operator=operator), BoardError),
            ("home projection", lambda db: HomeProjection.current(None, db, operator, datetime.now(timezone.utc)), AuthFailure),
        ]
        for name, call, error in fences:
            async with async_db() as db:
                if expect_ok:
                    await call(db)
                else:
                    with pytest.raises(error):
                        await call(db)
                    print("refused:", name)

    await check_all(expect_ok=True)
    monkeypatch.setattr(settings, "operator_auth_secret", "correct horse battery staple")
    assert local_no_login_active() is False
    await check_all(expect_ok=False)


def test_signed_native_fences_apply_the_local_root_rule():
    """Fences whose witnesses need a full native run carry the shared rule."""
    import inspect

    from src.work_board import near_text_native, opportunity_preference_native

    for function in (
        near_text_native.seal_input_authority,
        near_text_native.recheck_provider_contact,
        opportunity_preference_native._recheck_original_commitment,
    ):
        assert "local_root_marker_valid(root.token_hash)" in inspect.getsource(function), function.__name__


@pytest.mark.asyncio
async def test_local_route_auth_failure_from_a_dependency_is_typed(local_mode, app, async_db, monkeypatch):
    # A stale local-root proof deep inside the real goals-tree read must answer
    # 401 session_revoked, never a 500 traceback.
    monkeypatch.setattr("src.auth.ownership.local_root_marker_valid", lambda token_hash: False)
    async with _client(app) as client:
        response = await client.get("/api/goals/tree", headers={"origin": ORIGIN})
    assert response.status_code == 401, response.text
    assert response.json() == {"detail": {"code": "session_revoked"}}


@pytest.mark.asyncio
async def test_chat_turn_is_owned_by_local_root(local_mode, app, async_db, monkeypatch):
    monkeypatch.setattr("src.api.chat.should_use_direct_local_chat", lambda *args, **kwargs: True)
    monkeypatch.setattr("src.api.chat.direct_local_chat_route_error", AsyncMock(return_value=None))
    monkeypatch.setattr("src.api.chat.run_direct_local_chat", AsyncMock(return_value="Local reply."))
    async with _client(app) as client:
        response = await client.post("/api/chat", json={"message": "hello"}, headers={"origin": ORIGIN})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["response"] == "Local reply."
    operator = await authenticate_local_operator()
    from src.db.models import Session as ConversationSession

    async with async_db() as db:
        conversation = await db.get(ConversationSession, body["session_id"])
        assert conversation.owner_principal_id == operator.principal.principal_id


@pytest.mark.asyncio
async def test_password_mode_session_contract_is_unchanged(monkeypatch, client, async_db):
    monkeypatch.setattr(settings, "deployment_environment", "development")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "correct horse battery staple")
    # The flag is ignored while a credential is configured.
    monkeypatch.setattr(settings, "operator_auth_local_no_login", True)
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", "http://localhost:3001")
    anonymous = await client.get("/api/auth/session")
    assert anonymous.status_code == 401
    login = await client.post(
        "/api/auth/login",
        json={"password": "correct horse battery staple"},
        headers={"origin": "http://localhost:3001"},
    )
    assert login.status_code == 200
    client.cookies.set(settings.operator_auth_cookie_name, login.cookies.get(settings.operator_auth_cookie_name))
    session = await client.get("/api/auth/session")
    assert session.status_code == 200
    assert "auth_mode" not in session.json()
    assert "local_no_login" not in session.json()


# ── Lifespan, audit, runtime status and WebSocket journey ───────────────


def _make_local_sync_client(monkeypatch):
    tmpdir = tempfile.mkdtemp(prefix="seraph-local-no-login-")
    # Production engine configuration on a file, with its own pool (#1222):
    # installed below as the default database for every get_session caller.
    engine = db_engine.create_database_engine(
        f"sqlite+aiosqlite:///{os.path.join(tmpdir, 'seraph-test.db')}")
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _init_db():
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    async def _close_db():
        try:
            await drain_tracked_tasks(timeout_seconds=5.0)
        finally:
            await engine.dispose()

    patches = [patch.object(db_engine, "engine", engine),
               patch.object(db_engine, "async_session_factory", factory)]
    patches += [
        # #1024: the provider worker owns init_db/close_db in the composition.
        patch("src.runtime_plugins.worker.init_db", _init_db),
        patch("src.runtime_plugins.worker.close_db", _close_db),
        patch("src.runtime_plugins.application.init_scheduler", return_value=None),
        patch("src.runtime_plugins.application.shutdown_scheduler"),
        patch("src.memory.flush.flush_session_memory", AsyncMock(return_value=None)),
    ]
    for item in patches:
        item.start()
    from tests.support.application import composed_app
    stack = ExitStack()
    stack.callback(lambda: shutil.rmtree(tmpdir, ignore_errors=True))
    for item in reversed(patches):
        stack.callback(item.stop)
    client = TestClient(
        composed_app(),
        base_url=BASE_URL,
        client=("127.0.0.1", 52000),
        headers={"origin": ORIGIN},
    )
    stack.enter_context(client)
    return client, stack, factory


def test_lifespan_audits_mode_and_websocket_chat_journey(monkeypatch):
    _enable_local_mode(monkeypatch)

    async def _fake_stream(*args, **kwargs):
        yield "Local socket reply."

    client, stack, factory = _make_local_sync_client(monkeypatch)
    try:
        session = client.get("/api/auth/session")
        assert session.status_code == 200
        principal_id = session.json()["principal_id"]

        async def _audit_rows():
            async with factory() as db:
                return (
                    await db.execute(select(AuditEvent).where(AuditEvent.event_type == "operator_auth_mode"))
                ).scalars().all()

        rows = asyncio.run(_audit_rows())
        assert len(rows) == 1
        details = json.loads(rows[0].details_json)
        assert details["mode"] == "local_no_login"
        assert details["local_no_login"] is True
        assert details["principal_id"] == principal_id
        assert details["bind_host"] == "127.0.0.1"

        with (
            patch("src.api.ws.should_use_direct_local_chat", return_value=True),
            patch("src.api.ws.direct_local_chat_route_error", new=AsyncMock(return_value=None)),
            patch("src.api.ws.stream_direct_local_chat", _fake_stream),
            client.websocket_connect("/ws/chat", headers={"origin": ORIGIN, "host": HOST}) as ws,
        ):
            _ = ws.receive_text()
            ws.send_text(json.dumps({"type": "message", "message": "Hello"}))
            received = []
            while not received or received[-1]["type"] != "final":
                received.append(json.loads(ws.receive_text()))
        assert received[-1]["content"] == "Local socket reply."
        assert received[-1]["session_id"]

        async def _owner(session_id):
            from src.db.models import Session as ConversationSession

            async with factory() as db:
                return (await db.get(ConversationSession, session_id)).owner_principal_id

        assert asyncio.run(_owner(received[-1]["session_id"])) == principal_id

        with pytest.raises(Exception):
            with client.websocket_connect("/ws/chat", headers={"origin": "https://evil.example", "host": HOST}) as ws:
                ws.receive_text()
    finally:
        stack.close()
        with suppress(RuntimeError):
            asyncio.run(drain_tracked_tasks(timeout_seconds=5.0))


def test_runtime_status_reports_local_no_login(monkeypatch):
    _enable_local_mode(monkeypatch)
    client, stack, _factory = _make_local_sync_client(monkeypatch)
    try:
        monkeypatch.setattr(
            "src.api.model_fabric_settings.httpx.AsyncClient",
            forbidden_async_client("runtime status must not call provider transport", outcome=True),
        )
        response = client.get("/api/runtime/status")
        assert response.status_code == 200, response.text
        assert response.json()["operator_auth"] == {
            "mode": "local_no_login",
            "local_no_login": True,
            "login_required": False,
        }
    finally:
        stack.close()

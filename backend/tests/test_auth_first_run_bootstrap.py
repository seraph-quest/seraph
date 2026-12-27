"""Tests for fail-closed loopback first-run operator password bootstrap."""

from __future__ import annotations

import stat
from pathlib import Path

from fastapi import FastAPI
import httpx
import pytest

from config.settings import settings
from src.api.auth import router as auth_router
from src.auth.middleware import OperatorAuthMiddleware
from src.auth.service import (
    load_local_auth_secret_hash,
    local_auth_secret_file_path,
    verify_secret,
)

ORIGIN = "http://127.0.0.1:3001"
ORIGIN_HEADERS = {"origin": ORIGIN}
VALID_PASSWORD = "correct-horse-battery-staple"


def _make_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(OperatorAuthMiddleware)
    app.include_router(auth_router, prefix="/api/auth")
    return app


@pytest.fixture
def bootstrap_env(monkeypatch, tmp_path: Path, db):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "operator_auth_secret", "")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_local_no_login", False)
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_cookie_secure", False)
    return tmp_path


@pytest.mark.asyncio
async def test_bootstrap_succeeds_on_loopback_writes_0600_and_hot_loads(bootstrap_env: Path):
    app = _make_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 51234))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8004") as client:
        resp = await client.post(
            "/api/auth/bootstrap-local-secret",
            json={"password": VALID_PASSWORD},
            headers=ORIGIN_HEADERS,
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["authenticated"] is True
    assert body["session_id"]
    cookie_val = resp.cookies.get(settings.operator_auth_cookie_name)
    assert cookie_val

    secret_file = local_auth_secret_file_path()
    assert secret_file.is_file()
    assert not secret_file.is_symlink()
    mode = stat.S_IMODE(secret_file.stat().st_mode)
    assert mode == 0o600
    assert settings.operator_auth_secret_hash.startswith("pbkdf2_sha256$600000$")
    assert VALID_PASSWORD not in secret_file.read_text(encoding="ascii")
    assert await verify_secret(VALID_PASSWORD) is True

    # Repeat bootstrap must refuse with 409 auth_already_configured
    transport2 = httpx.ASGITransport(app=app, client=("127.0.0.1", 51235))
    async with httpx.AsyncClient(transport=transport2, base_url="http://127.0.0.1:8004") as client:
        repeat = await client.post(
            "/api/auth/bootstrap-local-secret",
            json={"password": "another-very-long-password"},
            headers=ORIGIN_HEADERS,
        )
    assert repeat.status_code == 409
    assert repeat.json()["detail"]["code"] == "auth_already_configured"


@pytest.mark.asyncio
async def test_bootstrap_succeeds_on_ipv6_loopback_and_startup_loader_reads_file(
    bootstrap_env: Path, monkeypatch
):
    app = _make_app()
    transport = httpx.ASGITransport(app=app, client=("::1", 51234))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8004") as client:
        resp = await client.post(
            "/api/auth/bootstrap-local-secret",
            json={"password": VALID_PASSWORD},
            headers=ORIGIN_HEADERS,
        )
    assert resp.status_code == 200, resp.text
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    assert load_local_auth_secret_hash() is True
    assert settings.operator_auth_secret_hash.startswith("pbkdf2_sha256$600000$")
    assert await verify_secret(VALID_PASSWORD) is True


@pytest.mark.asyncio
async def test_bootstrap_refuses_non_loopback_client_ip(bootstrap_env: Path):
    app = _make_app()
    transport = httpx.ASGITransport(app=app, client=("192.168.1.42", 51234))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8004") as client:
        resp = await client.post(
            "/api/auth/bootstrap-local-secret",
            json={"password": VALID_PASSWORD},
            headers=ORIGIN_HEADERS,
        )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "bootstrap_loopback_only"
    assert not local_auth_secret_file_path().exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header_name,header_value",
    [
        ("X-Forwarded-For", "127.0.0.1"),
        ("Forwarded", "for=127.0.0.1"),
        ("X-Real-IP", "127.0.0.1"),
        ("X-Forwarded-Host", "example.com"),
    ],
)
async def test_bootstrap_refuses_when_any_proxy_header_present(
    bootstrap_env: Path, header_name: str, header_value: str
):
    app = _make_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 51234))
    headers = {**ORIGIN_HEADERS, header_name: header_value}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8004") as client:
        resp = await client.post(
            "/api/auth/bootstrap-local-secret",
            json={"password": VALID_PASSWORD},
            headers=headers,
        )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "bootstrap_loopback_only"
    assert not local_auth_secret_file_path().exists()


@pytest.mark.asyncio
async def test_bootstrap_refuses_short_password(bootstrap_env: Path):
    app = _make_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 51234))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8004") as client:
        resp = await client.post(
            "/api/auth/bootstrap-local-secret",
            json={"password": "short"},
            headers=ORIGIN_HEADERS,
        )
    assert resp.status_code == 422
    assert not local_auth_secret_file_path().exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header_name,header_value",
    [
        ("X-Forwarded-Proto", "https"),
        ("X-Forwarded-Port", "443"),
        ("Via", "1.1 proxy"),
        ("True-Client-IP", "127.0.0.1"),
        ("CF-Connecting-IP", "127.0.0.1"),
        ("Tailscale-User-Login", "user@example.com"),
        ("Tailscale-Funnel-Request", "?1"),
        ("Sec-Fetch-Site", "cross-site"),
    ],
)
async def test_bootstrap_refuses_extended_proxy_and_cross_site_headers(
    bootstrap_env: Path, header_name: str, header_value: str
):
    app = _make_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 51234))
    headers = {**ORIGIN_HEADERS, header_name: header_value}
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8004") as client:
        resp = await client.post(
            "/api/auth/bootstrap-local-secret",
            json={"password": VALID_PASSWORD},
            headers=headers,
        )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "bootstrap_loopback_only"
    assert not local_auth_secret_file_path().exists()


@pytest.mark.asyncio
async def test_bootstrap_refuses_ipv4_mapped_and_missing_client_and_local_no_login(
    bootstrap_env: Path, monkeypatch
):
    app = _make_app()
    mapped = httpx.ASGITransport(app=app, client=("::ffff:127.0.0.1", 51234))
    async with httpx.AsyncClient(transport=mapped, base_url="http://127.0.0.1:8004") as client:
        resp = await client.post(
            "/api/auth/bootstrap-local-secret",
            json={"password": VALID_PASSWORD},
            headers=ORIGIN_HEADERS,
        )
    assert resp.status_code == 403
    assert resp.json()["detail"]["code"] == "bootstrap_loopback_only"

    # Simulate local_no_login_active() -> 409
    monkeypatch.setattr("src.api.auth.local_no_login_active", lambda: True)
    monkeypatch.setattr("src.auth.middleware.local_no_login_active", lambda: True)
    loopback = httpx.ASGITransport(app=app, client=("127.0.0.1", 51234))
    async with httpx.AsyncClient(transport=loopback, base_url="http://127.0.0.1:8004") as client:
        resp = await client.post(
            "/api/auth/bootstrap-local-secret",
            json={"password": VALID_PASSWORD},
            headers=ORIGIN_HEADERS,
        )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "local_no_login_active"

    # Missing client -> 403 (direct handler check)
    from src.api.auth import BootstrapLocalSecretRequest, bootstrap_local_secret
    from starlette.requests import Request
    from starlette.responses import Response
    monkeypatch.setattr("src.api.auth.local_no_login_active", lambda: False)
    req = Request({"type": "http", "method": "POST", "path": "/api/auth/bootstrap-local-secret", "headers": [], "client": None})
    with pytest.raises(Exception) as exc_info:
        await bootstrap_local_secret(BootstrapLocalSecretRequest(password=VALID_PASSWORD), Response(), req)
    assert getattr(exc_info.value, "status_code", None) == 403


def test_load_local_auth_secret_hash_fails_closed_on_unsafe_files(bootstrap_env: Path, monkeypatch):
    import os

    target = local_auth_secret_file_path()
    # Symlink -> RuntimeError
    other = bootstrap_env / "other.hash"
    other.write_text("pbkdf2_sha256$600000$aaaaaaaaaaaaaaaaaaaaaa==$bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb=\n", encoding="ascii")
    os.chmod(other, 0o600)
    target.symlink_to(other)
    with pytest.raises(RuntimeError):
        load_local_auth_secret_hash()
    target.unlink()

    # Corrupted contents -> RuntimeError
    target.write_text("not-a-valid-hash\n", encoding="ascii")
    os.chmod(target, 0o600)
    with pytest.raises(RuntimeError):
        load_local_auth_secret_hash()

    # World-readable -> RuntimeError
    target.write_text("pbkdf2_sha256$600000$aaaaaaaaaaaaaaaaaaaaaa==$bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb=\n", encoding="ascii")
    os.chmod(target, 0o644)
    with pytest.raises(RuntimeError):
        load_local_auth_secret_hash()

    # Non-overwrite protection: existing target prevents write_local_auth_secret_hash
    from src.auth.service import AuthFailure, write_local_auth_secret_hash
    os.chmod(target, 0o600)
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    with pytest.raises(AuthFailure) as exc_info:
        write_local_auth_secret_hash(VALID_PASSWORD)
    assert exc_info.value.code == "auth_already_configured"

"""End-to-end vault reload, operator token API, and launcher tests for PR B3."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from config.settings import settings
from src.auth.middleware import (
    MCP_SERVE_VAULT_PREFIX,
    McpServeScope,
    clear_mcp_serve_tokens,
    mcp_serve_vault_key,
    register_mcp_serve_token,
    reload_mcp_serve_tokens_from_vault,
)
from src.db.engine import get_session
from src.db.models import AuditEvent, Memory, MemoryKind, MemoryStatus, Secret
from src.vault.repository import vault_repository

ORIGIN = "http://localhost:3001"
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _configured_auth_and_workspace(monkeypatch, tmp_path: Path):
    clear_mcp_serve_tokens()
    monkeypatch.setattr(settings, "operator_auth_secret", "mcp-serve-b3-secret")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_cookie_secure", False)
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    yield
    clear_mcp_serve_tokens()


async def _login_operator(app, *, start_new_scope: bool = False) -> tuple[AsyncClient, dict[str, Any]]:
    cookie_client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await cookie_client.post(
        "/api/auth/login",
        json={"password": "mcp-serve-b3-secret", "start_new_scope": start_new_scope},
        headers={"origin": ORIGIN},
    )
    assert resp.status_code == 200, resp.text
    cookie = resp.cookies.get(settings.operator_auth_cookie_name)
    assert cookie
    cookie_client.cookies.set(settings.operator_auth_cookie_name, cookie)
    return cookie_client, resp.json()


@pytest.mark.asyncio
async def test_mcp_serve_token_full_vault_reload_journey_no_manual_register(
    app, client, async_db
) -> None:
    """Journey DoD: mint -> clear memory -> startup reload -> bearer calls -> delete -> 401."""
    cookie_client, session_info = await _login_operator(app)
    other_client, other_session = await _login_operator(app, start_new_scope=True)
    try:
        owner_principal = str(session_info["principal_id"])
        owner_session_id = str(session_info["session_id"])
        assert str(other_session["principal_id"]) != owner_principal

        async with get_session() as db:
            db.add(
                Memory(
                    id="mem-b3-journey-1",
                    content="B3 vault reload end-to-end verification memory.",
                    summary="B3 vault reload memory",
                    kind=MemoryKind.fact,
                    status=MemoryStatus.active,
                    source_session_id=owner_session_id,
                )
            )
            await db.flush()

        # Unauthenticated calls fail closed
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
            assert (await anon.get("/api/mcp/serve-tokens")).status_code == 401
            assert (
                await anon.post(
                    "/api/mcp/serve-tokens",
                    json={"scopes": ["memory:read"]},
                    headers={"origin": ORIGIN},
                )
            ).status_code == 401
            assert (
                await anon.delete(
                    "/api/mcp/serve-tokens/mcp_tok_" + "0" * 32,
                    headers={"origin": ORIGIN},
                )
            ).status_code == 401

        # Reject empty and unknown scopes (including non-existent drafts:write) with HTTP 400
        for bad_scopes in ([], ["unknown:scope"], ["drafts:write"], ["memory:read", "bogus"]):
            bad_resp = await cookie_client.post(
                "/api/mcp/serve-tokens",
                json={"scopes": bad_scopes},
                headers={"origin": ORIGIN},
            )
            assert bad_resp.status_code == 400, (bad_scopes, bad_resp.text)
            assert bad_resp.headers.get("cache-control") == "no-store"
            assert bad_resp.json()["detail"]["code"] == "mcp_serve_scope_invalid"

        # Mint scoped token bound to authenticated operator (NO manual register_mcp_serve_token)
        mint_resp = await cookie_client.post(
            "/api/mcp/serve-tokens",
            json={"scopes": ["memory:read", "drafts:create"], "label": "b3-journey"},
            headers={"origin": ORIGIN},
        )
        assert mint_resp.status_code == 201, mint_resp.text
        assert mint_resp.headers.get("cache-control") == "no-store"
        minted = mint_resp.json()
        token_id = minted["token_id"]
        plaintext = minted["token"]
        assert minted["scopes"] == ["drafts:create", "memory:read"]
        assert minted["label"] == "b3-journey"
        assert minted["operator_session_id"] == owner_session_id
        assert minted["active"] is True
        assert plaintext.startswith("seraph_mcp_")

        # Vault persists SHA-256 hash + metadata ONLY under seraph/mcp-serve/<token_id>
        vault_key = mcp_serve_vault_key(token_id)
        assert vault_key == f"seraph/mcp-serve/{token_id}"
        stored_raw = await vault_repository.get(vault_key, owner_principal_id=owner_principal)
        assert stored_raw is not None
        assert plaintext not in stored_raw
        stored = json.loads(stored_raw)
        assert stored["token_id"] == token_id
        assert "token" not in stored
        assert len(stored["token_sha256"]) == 64
        assert stored["owner_principal_id"] == owner_principal
        assert stored["operator_session_id"] == owner_session_id
        assert stored["scopes"] == ["drafts:create", "memory:read"]
        assert stored["active"] is True

        # Audit event contains neither plaintext token nor token hash
        async with get_session() as db:
            events = (
                await db.execute(
                    select(AuditEvent).where(AuditEvent.details_json.contains(token_id))
                )
            ).scalars().all()
        assert events, "expected redacted mint audit event"
        for event in events:
            assert plaintext not in (event.details_json or "")
            assert stored["token_sha256"] not in (event.details_json or "")
            parsed_event = json.loads(event.details_json or "{}")
            assert parsed_event.get("lineage") == {
                "principal_id": owner_principal,
                "session_id": owner_session_id,
            }

        # GET /api/mcp/serve-tokens lists active metadata with ZERO secrets
        list_resp = await cookie_client.get("/api/mcp/serve-tokens")
        assert list_resp.status_code == 200, list_resp.text
        assert list_resp.headers.get("cache-control") == "no-store"
        listed_tokens = list_resp.json()["tokens"]
        assert len(listed_tokens) == 1
        assert listed_tokens[0]["token_id"] == token_id
        assert listed_tokens[0]["scopes"] == ["drafts:create", "memory:read"]
        assert "token" not in listed_tokens[0]
        assert "token_sha256" not in listed_tokens[0]
        assert plaintext not in list_resp.text
        assert stored["token_sha256"] not in list_resp.text

        # Another operator cannot see or delete this token
        other_list = await other_client.get("/api/mcp/serve-tokens")
        assert other_list.status_code == 200
        assert other_list.json()["tokens"] == []
        other_del = await other_client.delete(
            f"/api/mcp/serve-tokens/{token_id}",
            headers={"origin": ORIGIN},
        )
        assert other_del.status_code == 404

        # Clear in-memory cache -> bearer immediately rejected (401)
        clear_mcp_serve_tokens()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as mcp_client:
            headers = {"Authorization": f"Bearer {plaintext}"}
            assert (await mcp_client.get("/api/memory/records", headers=headers)).status_code == 401

            # Simulate startup reload with NO owner_principal_id argument
            reloaded = await reload_mcp_serve_tokens_from_vault()
            assert reloaded == 1

            # In-scope memory read succeeds (200)
            mem_resp = await mcp_client.get(
                "/api/memory/records",
                params={"q": "B3 vault reload", "limit": 5},
                headers=headers,
            )
            assert mem_resp.status_code == 200, mem_resp.text
            assert any(r["id"] == "mem-b3-journey-1" for r in mem_resp.json()["records"])

            # In-scope local draft creation succeeds (201)
            draft_resp = await mcp_client.post(
                "/api/drafts/local",
                json={
                    "target_channel": "note",
                    "recipient": "self",
                    "body": "Created via reloaded vault-backed MCP-serve token.",
                },
                headers=headers,
            )
            assert draft_resp.status_code == 201, draft_resp.text

            # Out-of-scope route denied (403)
            denied_tasks = await mcp_client.get("/api/work-board/tasks", headers=headers)
            assert denied_tasks.status_code == 403
            assert denied_tasks.json()["detail"]["code"] == "mcp_serve_scope_denied"

            # Management route forbidden to MCP-serve bearer (403)
            denied_mgmt = await mcp_client.get("/api/mcp/serve-tokens", headers=headers)
            assert denied_mgmt.status_code == 403
            assert denied_mgmt.json()["detail"]["code"] == "mcp_serve_route_forbidden"

            # Owner deletes token -> vault removed, memory revoked, subsequent bearer returns 401
            del_resp = await cookie_client.delete(
                f"/api/mcp/serve-tokens/{token_id}",
                headers={"origin": ORIGIN},
            )
            assert del_resp.status_code == 200, del_resp.text
            assert del_resp.headers.get("cache-control") == "no-store"
            assert del_resp.json() == {"status": "revoked", "token_id": token_id}

            after_del = await mcp_client.get("/api/memory/records", headers=headers)
            assert after_del.status_code == 401

            # Reloading again must NOT resurrect deleted/revoked token
            assert await reload_mcp_serve_tokens_from_vault() == 0
            assert (await mcp_client.get("/api/memory/records", headers=headers)).status_code == 401

        async with get_session() as db:
            revoke_events = (
                await db.execute(
                    select(AuditEvent).where(AuditEvent.details_json.contains(token_id))
                )
            ).scalars().all()
        assert any("revoke" in (e.tool_name or "") or "revoke" in (e.summary or "").lower() for e in revoke_events), (
            "expected redacted revoke audit event"
        )
        for event in revoke_events:
            assert plaintext not in (event.details_json or "")
            assert stored["token_sha256"] not in (event.details_json or "")
            parsed_event = json.loads(event.details_json or "{}")
            assert parsed_event.get("lineage") == {
                "principal_id": owner_principal,
                "session_id": owner_session_id,
            }

        assert await vault_repository.get(vault_key, owner_principal_id=owner_principal) is None
        assert (await cookie_client.get("/api/mcp/serve-tokens")).json()["tokens"] == []
    finally:
        await other_client.aclose()
        await cookie_client.aclose()


@pytest.mark.asyncio
async def test_startup_vault_reload_rejects_tampered_owner_and_key_mismatch(
    app, client, async_db
) -> None:
    """Per-token vault rows whose owner or token_id disagrees with the Secret row are rejected."""
    cookie_client, session_info = await _login_operator(app)
    try:
        owner_principal = str(session_info["principal_id"])
        owner_session_id = str(session_info["session_id"])

        bad_id = "mcp_tok_" + "a" * 32
        other_id = "mcp_tok_" + "b" * 32
        # Tampered owner_principal_id inside owner's Secret row
        await vault_repository.store(
            mcp_serve_vault_key(bad_id),
            json.dumps(
                {
                    "token_id": bad_id,
                    "token_sha256": "1" * 64,
                    "scopes": [McpServeScope.TASKS_READ.value],
                    "owner_principal_id": "operator:spoofed",
                    "operator_session_id": owner_session_id,
                    "active": True,
                }
            ),
            owner_principal_id=owner_principal,
        )
        # Tampered token_id disagreeing with vault key suffix
        await vault_repository.store(
            mcp_serve_vault_key(other_id),
            json.dumps(
                {
                    "token_id": "mcp_tok_" + "c" * 32,
                    "token_sha256": "2" * 64,
                    "scopes": [McpServeScope.TASKS_READ.value],
                    "owner_principal_id": owner_principal,
                    "operator_session_id": owner_session_id,
                    "active": True,
                }
            ),
            owner_principal_id=owner_principal,
        )
        # Confirm both rows exist in SQLite yet reload rejects both
        async with get_session() as db:
            rows = (await db.execute(select(Secret))).scalars().all()
            assert len(rows) == 2
        assert await reload_mcp_serve_tokens_from_vault() == 0
    finally:
        await cookie_client.aclose()


@pytest.mark.asyncio
async def test_vault_prefix_case_sensitivity_escaping_and_entry_validation(
    app, client, async_db
) -> None:
    """Verify exact prefix matching, canonical key suffix, hash validation, and non-empty scopes."""
    cookie_client, session_info = await _login_operator(app)
    try:
        owner_principal = str(session_info["principal_id"])
        owner_session_id = str(session_info["session_id"])

        # 1. Exact case-sensitivity and LIKE wildcard escaping on list_by_prefix
        canonical_id = "mcp_tok_" + "d" * 32
        await vault_repository.store(
            mcp_serve_vault_key(canonical_id),
            json.dumps(
                {
                    "token_id": canonical_id,
                    "token_sha256": "3" * 64,
                    "scopes": [McpServeScope.TASKS_READ.value],
                    "owner_principal_id": owner_principal,
                    "operator_session_id": owner_session_id,
                    "created_at": "2026-12-21T00:00:00Z",
                    "active": True,
                }
            ),
            owner_principal_id=owner_principal,
        )
        await vault_repository.store(
            f"SERAPH/mcp-serve/mcp_tok_{'e' * 32}",
            "not-matching-case",
            owner_principal_id=owner_principal,
        )
        await vault_repository.store(
            "prefix_alpha",
            "match",
            owner_principal_id=owner_principal,
        )
        await vault_repository.store(
            "prefixXbeta",
            "must-not-match-underscore-wildcard",
            owner_principal_id=owner_principal,
        )
        prefix_rows = await vault_repository.list_by_prefix(
            MCP_SERVE_VAULT_PREFIX, owner_principal_id=owner_principal
        )
        assert [row[0] for row in prefix_rows] == [mcp_serve_vault_key(canonical_id)]
        escaped_rows = await vault_repository.list_by_prefix(
            "prefix_", owner_principal_id=owner_principal
        )
        assert [row[0] for row in escaped_rows] == ["prefix_alpha"]

        # 2. Non-canonical key suffix rejected
        for bad_suffix in ("mcp_tok_BAD", "..", "nested/id"):
            await vault_repository.store(
                f"{MCP_SERVE_VAULT_PREFIX}{bad_suffix}",
                json.dumps(
                    {
                        "token_id": bad_suffix,
                        "token_sha256": "4" * 64,
                        "scopes": [McpServeScope.TASKS_READ.value],
                        "owner_principal_id": owner_principal,
                        "operator_session_id": owner_session_id,
                        "active": True,
                    }
                ),
                owner_principal_id=owner_principal,
            )

        # 3. Malformed token_sha256 with plaintext token MUST fail closed (no fallback)
        malformed_id = "mcp_tok_" + "f" * 32
        await vault_repository.store(
            mcp_serve_vault_key(malformed_id),
            json.dumps(
                {
                    "token_id": malformed_id,
                    "token_sha256": "not-a-sha256",
                    "token": "plaintext_should_never_be_used_as_fallback",
                    "scopes": [McpServeScope.TASKS_READ.value],
                    "owner_principal_id": owner_principal,
                    "operator_session_id": owner_session_id,
                    "active": True,
                }
            ),
            owner_principal_id=owner_principal,
        )

        # 4. Plaintext token WITHOUT token_sha256 rejected for per-token rows
        plaintext_only_id = "mcp_tok_" + "9" * 32
        await vault_repository.store(
            mcp_serve_vault_key(plaintext_only_id),
            json.dumps(
                {
                    "token_id": plaintext_only_id,
                    "token": "plaintext_only_per_token_row_secret",
                    "scopes": [McpServeScope.TASKS_READ.value],
                    "owner_principal_id": owner_principal,
                    "operator_session_id": owner_session_id,
                    "active": True,
                }
            ),
            owner_principal_id=owner_principal,
        )

        # 5. Empty scopes rejected by both reload and GET /api/mcp/serve-tokens
        empty_scope_id = "mcp_tok_" + "8" * 32
        await vault_repository.store(
            mcp_serve_vault_key(empty_scope_id),
            json.dumps(
                {
                    "token_id": empty_scope_id,
                    "token_sha256": "5" * 64,
                    "scopes": [],
                    "owner_principal_id": owner_principal,
                    "operator_session_id": owner_session_id,
                    "created_at": "2026-12-21T00:00:00Z",
                    "active": True,
                }
            ),
            owner_principal_id=owner_principal,
        )

        # Only canonical_id survives reload and GET listing
        assert await reload_mcp_serve_tokens_from_vault() == 1
        listed = (await cookie_client.get("/api/mcp/serve-tokens")).json()["tokens"]
        assert [item["token_id"] for item in listed] == [canonical_id]
    finally:
        await cookie_client.aclose()


@pytest.mark.asyncio
async def test_delete_records_digest_revocation_when_cache_empty(app, client, async_db) -> None:
    """DELETE after restart (empty in-memory cache) still records digest revocation."""
    cookie_client, session_info = await _login_operator(app)
    try:
        mint_resp = await cookie_client.post(
            "/api/mcp/serve-tokens",
            json={"scopes": ["tasks:read"]},
            headers={"origin": ORIGIN},
        )
        assert mint_resp.status_code == 201
        minted = mint_resp.json()
        clear_mcp_serve_tokens()

        del_resp = await cookie_client.delete(
            f"/api/mcp/serve-tokens/{minted['token_id']}",
            headers={"origin": ORIGIN},
        )
        assert del_resp.status_code == 200

        with pytest.raises(ValueError, match="revoked"):
            register_mcp_serve_token(
                token=minted["token"],
                scopes=[McpServeScope.TASKS_READ],
                owner_principal_id=str(session_info["principal_id"]),
                operator_session_id=str(session_info["session_id"]),
                token_id="mcp_tok_" + "7" * 32,
            )
    finally:
        await cookie_client.aclose()


@pytest.mark.asyncio
async def test_mcp_serve_token_routes_exempt_when_external_adapters_seam_closed(
    app, client, async_db
) -> None:
    """Minting/listing/revoking local MCP-serve tokens works even when external_adapters_seam is closed."""
    from src.runtime_plugins.bridge import cordis_host
    from src.runtime_plugins.external_adapters import external_adapters_seam

    cookie_client, _session_info = await _login_operator(app)
    try:
        status = await external_adapters_seam.attach(
            cordis_host,
            bundles=("seraph-cockpit",),
            audit=False,
        )
        assert status["reason"] == "capability_bundle_not_selected"

        mint_resp = await cookie_client.post(
            "/api/mcp/serve-tokens",
            json={"scopes": ["tasks:read"]},
            headers={"origin": ORIGIN},
        )
        assert mint_resp.status_code == 201, mint_resp.text
        token_id = mint_resp.json()["token_id"]

        list_resp = await cookie_client.get("/api/mcp/serve-tokens")
        assert list_resp.status_code == 200
        assert any(item["token_id"] == token_id for item in list_resp.json()["tokens"])

        del_resp = await cookie_client.delete(
            f"/api/mcp/serve-tokens/{token_id}",
            headers={"origin": ORIGIN},
        )
        assert del_resp.status_code == 200
    finally:
        await external_adapters_seam.attach(cordis_host, bundles=None, audit=False)
        await cookie_client.aclose()


def test_manage_sh_mcp_serve_refuses_cli_argv_tokens_and_non_loopback() -> None:
    manage = REPO_ROOT / "manage.sh"

    for args in (
        ["-e", "dev", "mcp-serve", "stdio", "--token", "secret"],
        ["-e", "dev", "mcp-serve", "http", "--backend-token=secret"],
        ["-e", "dev", "mcp-serve", "http", "--host", "0.0.0.0"],
        ["-e", "dev", "mcp-serve", "stdio", "--token-stdin"],
        ["-e", "dev", "mcp-serve", "http", "--port", "99999"],
        ["-e", "dev", "mcp-serve", "http", "--bogus=secret"],
    ):
        result = subprocess.run(
            ["bash", str(manage), *args],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(REPO_ROOT),
        )
        assert result.returncode != 0, (args, result.stdout, result.stderr)
        assert "secret" not in result.stdout
        assert "secret" not in result.stderr

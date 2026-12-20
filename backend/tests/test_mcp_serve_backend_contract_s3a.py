"""Real FastAPI backend contract tests for scoped `seraph-mcp-serve` auth & `/api/drafts/local` (#1685 / S3a)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from sqlalchemy import func, select

from config.settings import settings
from src.auth.middleware import (
    McpServeScope,
    clear_mcp_serve_tokens,
    register_mcp_serve_token,
    reload_mcp_serve_tokens_from_vault,
    revoke_mcp_serve_token,
)
from src.db.engine import get_session
from src.db.fact_models import MemoryFact
from src.db.models import (
    AuditEvent,
    Goal,
    Memory,
    MemoryEntity,
    MemoryKind,
    MemoryStatus,
    OperatorIdentity,
    OperatorSession,
)
from src.vault.repository import vault_repository

ORIGIN = "http://localhost:3001"


@pytest.fixture(autouse=True)
def _configured_auth_and_workspace(monkeypatch, tmp_path: Path):
    clear_mcp_serve_tokens()
    monkeypatch.setattr(settings, "operator_auth_secret", "mcp-serve-contract-secret")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(settings, "operator_auth_allowed_hosts", "test,localhost,127.0.0.1")
    monkeypatch.setattr(settings, "operator_auth_allowed_origins", ORIGIN)
    monkeypatch.setattr(settings, "operator_auth_cookie_secure", False)
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    yield
    clear_mcp_serve_tokens()


async def _login_operator(app) -> tuple[AsyncClient, dict[str, Any]]:
    cookie_client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    resp = await cookie_client.post(
        "/api/auth/login",
        json={"password": "mcp-serve-contract-secret"},
        headers={"origin": ORIGIN},
    )
    assert resp.status_code == 200, resp.text
    cookie = resp.cookies.get(settings.operator_auth_cookie_name)
    assert cookie
    cookie_client.cookies.set(settings.operator_auth_cookie_name, cookie)
    return cookie_client, resp.json()


async def _seed_owner_fixtures(session_info: dict[str, Any]) -> dict[str, str]:
    principal_id = str(session_info["principal_id"])
    session_id = str(session_info["session_id"])

    goal_id = "goal-s3a-contract-1"
    entity_id = "ent-s3a-project-1"

    async with get_session() as db:
        session_row = await db.get(OperatorSession, session_id)
        assert session_row is not None
        if session_row.operator_identity_id:
            identity_id = session_row.operator_identity_id
        else:
            identity = OperatorIdentity()
            db.add(identity)
            await db.flush()
            session_row.operator_identity_id = identity.id
            db.add(session_row)
            identity_id = identity.id

        db.add(
            Memory(
                id="mem-s3a-1",
                content="Seraph Release 3 ships local-first MCP serve.",
                summary="Seraph local-first MCP serve fact",
                kind=MemoryKind.fact,
                status=MemoryStatus.active,
                source_session_id=session_id,
            )
        )
        db.add(
            MemoryEntity(
                id=entity_id,
                canonical_key="project:seraph",
                canonical_name="Seraph",
                entity_type="project",
            )
        )
        await db.flush()
        db.add(
            MemoryFact(
                fact_id="fact-s3a-1",
                owner_identity_id=identity_id,
                entity_id=entity_id,
                predicate="note",
                value_text="Seraph is local-first",
                claim_key=f"{entity_id}:note:seraph is local-first",
                origin_proposal_id="prop-s3a-1",
                status="active",
            )
        )
        db.add(
            Goal(
                id=goal_id,
                title="Ship Release 3",
                status="active",
                revision=1,
                owner_principal_id=principal_id,
                owner_session_id=session_id,
            )
        )
        await db.flush()

    return {
        "principal_id": principal_id,
        "session_id": session_id,
        "identity_id": identity_id,
        "goal_id": goal_id,
        "entity_id": entity_id,
    }


@pytest.mark.asyncio
async def test_mcp_serve_all_five_routes_and_csrf_separation(app, client, async_db) -> None:
    # Ensure middleware gates are attached via `client` fixture, then create fresh clients.
    cookie_client, session_info = await _login_operator(app)
    try:
        seeded = await _seed_owner_fixtures(session_info)
        bearer_token = "mcp_serve_all_scopes_secret_token_001"
        register_mcp_serve_token(
            token=bearer_token,
            scopes=list(McpServeScope),
            owner_principal_id=seeded["principal_id"],
            operator_session_id=seeded["session_id"],
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as mcp_client:
            headers = {"Authorization": f"Bearer {bearer_token}"}

            # 1. GET /api/memory/records
            mem_resp = await mcp_client.get(
                "/api/memory/records",
                params={"q": "local-first", "limit": 10},
                headers=headers,
            )
            assert mem_resp.status_code == 200, mem_resp.text
            mem_body = mem_resp.json()
            assert "records" in mem_body
            assert any(r["id"] == "mem-s3a-1" for r in mem_body["records"])

            # 2. GET /api/memory/entities/{entity_id}/facts
            facts_resp = await mcp_client.get(
                f"/api/memory/entities/{seeded['entity_id']}/facts",
                params={"limit": 10},
                headers=headers,
            )
            assert facts_resp.status_code == 200, facts_resp.text
            facts_body = facts_resp.json()
            assert facts_body["entity_id"] == seeded["entity_id"]
            assert facts_body["facts"][0]["value_text"] == "Seraph is local-first"

            # 3. POST /api/work-board/tasks (no Origin header; real WorkBoardTaskCreate contract)
            create_task_resp = await mcp_client.post(
                "/api/work-board/tasks",
                json={
                    "title": "Verify S3a MCP backend contract",
                    "body": "Created via scoped MCP-serve bearer token",
                    "goal_id": seeded["goal_id"],
                    "goal_revision": 1,
                    "status": "triage",
                    "priority": 75,
                    "idempotency_key": "mcp-contract-task-1",
                },
                headers=headers,
            )
            assert create_task_resp.status_code == 200, create_task_resp.text
            created_task = create_task_resp.json()["task"]
            task_id = created_task["task_id"]
            assert created_task["priority"] == 75
            assert created_task["status"] == "triage"

            # 4. GET /api/work-board/tasks & GET /api/work-board/tasks/{task_id}
            list_resp = await mcp_client.get(
                "/api/work-board/tasks",
                params={"status": "triage", "limit": 10},
                headers=headers,
            )
            assert list_resp.status_code == 200, list_resp.text
            assert any(t["task_id"] == task_id for t in list_resp.json()["tasks"])

            get_resp = await mcp_client.get(
                f"/api/work-board/tasks/{task_id}",
                headers=headers,
            )
            assert get_resp.status_code == 200, get_resp.text
            assert get_resp.json()["task"]["task_id"] == task_id

            # 5. POST /api/drafts/local (no Origin header; local-only unsent draft)
            draft_resp = await mcp_client.post(
                "/api/drafts/local",
                json={
                    "target_channel": "email",
                    "recipient": "ops@example.com",
                    "subject": "S3a Status",
                    "body": "Local draft only; never auto-sent.",
                    "draft_kind": "unsent_local_draft",
                    "auto_send": False,
                    "delivery_mode": "local_draft_only",
                },
                headers=headers,
            )
            assert draft_resp.status_code == 201, draft_resp.text
            draft_body = draft_resp.json()
            assert draft_body["draft_kind"] == "unsent_local_draft"
            assert draft_body["auto_send"] is False
            assert draft_body["sent"] is False
            assert draft_body["delivery_mode"] == "local_draft_only"

            # Attempting auto_send=True fails closed with 422
            bad_draft = await mcp_client.post(
                "/api/drafts/local",
                json={
                    "target_channel": "email",
                    "recipient": "ops@example.com",
                    "body": "nope",
                    "auto_send": True,
                },
                headers=headers,
            )
            assert bad_draft.status_code == 422

        # Owner readback over authenticated browser session sees the persisted local draft
        readback = await cookie_client.get("/api/drafts/local")
        assert readback.status_code == 200, readback.text
        assert readback.json()["total_count"] == 1
        assert readback.json()["drafts"][0]["draft_id"] == draft_body["draft_id"]

        # Browser cookie POST WITHOUT Origin MUST STILL FAIL CSRF with 403!
        cookie_no_origin_draft = await cookie_client.post(
            "/api/drafts/local",
            json={
                "target_channel": "note",
                "recipient": "self",
                "body": "csrf attempt",
            },
        )
        assert cookie_no_origin_draft.status_code == 403
        assert cookie_no_origin_draft.json()["detail"]["code"] == "mutation_origin_required"

        cookie_no_origin_task = await cookie_client.post(
            "/api/work-board/tasks",
            json={
                "title": "csrf task",
                "goal_id": seeded["goal_id"],
                "goal_revision": 1,
                "idempotency_key": "csrf-1",
            },
        )
        assert cookie_no_origin_task.status_code == 403
        assert cookie_no_origin_task.json()["detail"]["code"] == "mutation_origin_required"

        # Cookie POST WITH valid Origin still works normally
        cookie_with_origin = await cookie_client.post(
            "/api/drafts/local",
            json={"target_channel": "note", "recipient": "self", "body": "browser draft"},
            headers={"origin": ORIGIN},
        )
        assert cookie_with_origin.status_code == 201
    finally:
        await cookie_client.aclose()


@pytest.mark.asyncio
async def test_mcp_serve_enforces_server_side_scopes_route_allowlist_and_revocation(app, client, async_db) -> None:
    cookie_client, session_info = await _login_operator(app)
    try:
        seeded = await _seed_owner_fixtures(session_info)

        # Register a facts:read-ONLY token and verify client X-Seraph-Mcp-Scope header is NEVER trusted
        facts_only_token = "mcp_serve_facts_only_token_0002"
        binding = register_mcp_serve_token(
            token=facts_only_token,
            scopes=[McpServeScope.FACTS_READ],
            owner_principal_id=seeded["principal_id"],
            operator_session_id=seeded["session_id"],
        )

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as mcp_client:
            spoofed_headers = {
                "Authorization": f"Bearer {facts_only_token}",
                "X-Seraph-Mcp-Scope": "memory:read,tasks:write,drafts:create",
            }

            # Allowed: GET /api/memory/entities/{id}/facts and GET /api/memory/records?kind=fact
            assert (
                await mcp_client.get(
                    f"/api/memory/entities/{seeded['entity_id']}/facts",
                    headers=spoofed_headers,
                )
            ).status_code == 200
            assert (
                await mcp_client.get(
                    "/api/memory/records",
                    params={"kind": "fact"},
                    headers=spoofed_headers,
                )
            ).status_code == 200

            # Duplicate `kind` query parameters fail closed with 400
            dup_kind = await mcp_client.get(
                "/api/memory/records?kind=fact&kind=preference",
                headers=spoofed_headers,
            )
            assert dup_kind.status_code == 400
            assert dup_kind.json()["detail"]["code"] == "mcp_serve_query_invalid"

            # Denied by server-side scope (403) despite spoofed header!
            for method, path, body in (
                ("GET", "/api/memory/records", None),
                ("GET", "/api/work-board/tasks", None),
                (
                    "POST",
                    "/api/work-board/tasks",
                    {
                        "title": "Blocked",
                        "goal_id": seeded["goal_id"],
                        "goal_revision": 1,
                        "idempotency_key": "blocked-1",
                    },
                ),
                (
                    "POST",
                    "/api/drafts/local",
                    {"target_channel": "note", "recipient": "self", "body": "blocked"},
                ),
            ):
                resp = await mcp_client.request(method, path, json=body, headers=spoofed_headers)
                assert resp.status_code == 403, (method, path, resp.text)
                assert resp.json()["detail"]["code"] == "mcp_serve_scope_denied"

            # Disallowed routes fail closed with 403 mcp_serve_route_forbidden
            for method, path in (
                ("GET", "/api/settings"),
                ("GET", "/api/drafts/local"),
                ("GET", "/api/auth/session"),
                ("POST", "/api/chat"),
            ):
                resp = await mcp_client.request(method, path, headers=spoofed_headers)
                assert resp.status_code == 403, (method, path, resp.text)
                assert resp.json()["detail"]["code"] == "mcp_serve_route_forbidden"

            # Transport hardening: Origin or Cookie paired with MCP-serve bearer fails with 403
            with_origin = await mcp_client.get(
                f"/api/memory/entities/{seeded['entity_id']}/facts",
                headers={**spoofed_headers, "Origin": ORIGIN},
            )
            assert with_origin.status_code == 403
            assert with_origin.json()["detail"]["code"] == "mcp_serve_transport_denied"

            with_cookie = await mcp_client.get(
                f"/api/memory/entities/{seeded['entity_id']}/facts",
                headers={**spoofed_headers, "Cookie": "seraph_session=ambient"},
            )
            assert with_cookie.status_code == 403
            assert with_cookie.json()["detail"]["code"] == "mcp_serve_transport_denied"

            # Unknown bearer token fails with 401
            bad_tok = await mcp_client.get(
                "/api/work-board/tasks",
                headers={"Authorization": "Bearer unknown_mcp_serve_token_999999"},
            )
            assert bad_tok.status_code == 401
            assert bad_tok.json()["detail"]["code"] == "mcp_serve_token_invalid"

            # Revoking token immediately returns 401
            assert revoke_mcp_serve_token(binding.token_id) is True
            revoked_resp = await mcp_client.get(
                f"/api/memory/entities/{seeded['entity_id']}/facts",
                headers=spoofed_headers,
            )
            assert revoked_resp.status_code == 401
            assert revoked_resp.json()["detail"]["code"] == "mcp_serve_token_invalid"
    finally:
        await cookie_client.aclose()


@pytest.mark.asyncio
async def test_mcp_serve_owner_scoped_vault_reload_revocation_and_zero_audit_amplification(
    app, client, async_db
) -> None:
    cookie_client, session_info = await _login_operator(app)
    try:
        seeded = await _seed_owner_fixtures(session_info)
        vault_token = "mcp_serve_vault_backed_token_7777"
        cross_owner_token = "mcp_serve_cross_owner_spoof_8888"
        vault_token_2 = "mcp_serve_vault_logout_token_9999"

        # Store owner-scoped vault entry containing both valid owner entries and a cross-owner spoof
        await vault_repository.store(
            "mcp_serve.tokens",
            json.dumps(
                [
                    {
                        "token_id": "vault-mcp-1",
                        "token": vault_token,
                        "scopes": ["tasks:read"],
                        "owner_principal_id": seeded["principal_id"],
                        "operator_session_id": seeded["session_id"],
                        "active": True,
                    },
                    {
                        "token_id": "vault-mcp-2",
                        "token": vault_token_2,
                        "scopes": ["tasks:read"],
                        "owner_principal_id": seeded["principal_id"],
                        "operator_session_id": seeded["session_id"],
                        "active": True,
                    },
                    {
                        "token_id": "vault-mcp-spoof",
                        "token": cross_owner_token,
                        "scopes": ["tasks:read"],
                        "owner_principal_id": "operator:other-owner",
                        "operator_session_id": seeded["session_id"],
                        "active": True,
                    },
                ]
            ),
            description="Owner-scoped MCP-serve token bindings for test",
            owner_principal_id=seeded["principal_id"],
        )

        # Explicit owner-scoped reload loads ONLY entries belonging to that owner
        loaded_count = await reload_mcp_serve_tokens_from_vault(
            owner_principal_id=seeded["principal_id"],
        )
        assert loaded_count == 2

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as mcp_client:
            # 1. Owner-scoped vault token succeeds (200); cross-owner spoof entry rejected (401)
            ok = await mcp_client.get(
                "/api/work-board/tasks",
                headers={"Authorization": f"Bearer {vault_token}"},
            )
            assert ok.status_code == 200

            spoof = await mcp_client.get(
                "/api/work-board/tasks",
                headers={"Authorization": f"Bearer {cross_owner_token}"},
            )
            assert spoof.status_code == 401

            # 2. Revoking a vault-loaded token immediately blocks it (401) AND survives reload
            assert revoke_mcp_serve_token("vault-mcp-1") is True
            revoked_now = await mcp_client.get(
                "/api/work-board/tasks",
                headers={"Authorization": f"Bearer {vault_token}"},
            )
            assert revoked_now.status_code == 401

            reloaded_after_revoke = await reload_mcp_serve_tokens_from_vault(
                owner_principal_id=seeded["principal_id"],
            )
            assert reloaded_after_revoke == 1
            still_revoked = await mcp_client.get(
                "/api/work-board/tasks",
                headers={"Authorization": f"Bearer {vault_token}"},
            )
            assert still_revoked.status_code == 401

            # 3. Flooding invalid bearer requests writes ZERO AuditEvent rows to SQLite
            async with get_session() as db:
                audit_before = int(
                    (await db.execute(select(func.count()).select_from(AuditEvent))).scalar_one()
                )
            for idx in range(20):
                bad = await mcp_client.get(
                    "/api/work-board/tasks",
                    headers={"Authorization": f"Bearer invalid_token_12345678_{idx:02d}"},
                )
                assert bad.status_code == 401
            async with get_session() as db:
                audit_after = int(
                    (await db.execute(select(func.count()).select_from(AuditEvent))).scalar_one()
                )
            assert audit_after == audit_before

            # 4. Logging out revokes the bound OperatorSession -> remaining vault token fails (401)
            assert (
                await mcp_client.get(
                    "/api/work-board/tasks",
                    headers={"Authorization": f"Bearer {vault_token_2}"},
                )
            ).status_code == 200
            logout = await cookie_client.post("/api/auth/logout", headers={"origin": ORIGIN})
            assert logout.status_code == 204
            after_logout = await mcp_client.get(
                "/api/work-board/tasks",
                headers={"Authorization": f"Bearer {vault_token_2}"},
            )
            assert after_logout.status_code == 401
            assert after_logout.json()["detail"]["code"] == "mcp_serve_owner_unavailable"
    finally:
        await cookie_client.aclose()

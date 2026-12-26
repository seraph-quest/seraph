"""Tests for session HTTP endpoints (src/api/sessions.py)."""

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

from config.settings import settings
from src.agent.session import SessionManager
from src.auth.service import create_session
from src.db.models import Session
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.tools.process_tools import process_runtime_manager, start_process

_TEST_OPERATOR_ID = "operator:test-bypass"


@pytest_asyncio.fixture(autouse=True)
async def session_operator(client, async_db, monkeypatch):
    """Bind positive session fixtures to a persisted authenticated Root."""

    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "sessions-api-test-secret")
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    token, operator = await create_session()
    monkeypatch.setattr(sys.modules[__name__], "_TEST_OPERATOR_ID", operator.principal.principal_id)
    client.cookies.set(settings.operator_auth_cookie_name, token)
    client.headers["Origin"] = "http://localhost:3001"
    return operator


@pytest.fixture
def sm():
    return SessionManager()


class TestListSessions:
    async def test_empty(self, client):
        res = await client.get("/api/sessions")
        assert res.status_code == 200
        assert res.json() == []

    async def test_with_data(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("s1", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.get_or_create("s2", owner_principal_id=_TEST_OPERATOR_ID)
        res = await client.get("/api/sessions")
        assert res.status_code == 200
        assert len(res.json()) == 2

    async def test_excludes_sessions_owned_by_another_principal(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("owned", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.get_or_create("foreign", owner_principal_id="operator:other")

        res = await client.get("/api/sessions")

        assert res.status_code == 200
        assert [item["id"] for item in res.json()] == ["owned"]


class TestSearchSessions:
    async def test_search_success(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("s1", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.add_message("s1", "user", "Need a weather briefing")
        res = await client.get("/api/sessions/search", params={"q": "weather"})
        assert res.status_code == 200
        payload = res.json()
        assert len(payload) == 1
        assert payload[0]["session_id"] == "s1"

    async def test_search_excludes_current_session(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("s1", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.add_message("s1", "user", "Need a weather briefing")
        await sm.get_or_create("s2", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.add_message("s2", "user", "Need another weather briefing")

        res = await client.get(
            "/api/sessions/search",
            params={"q": "weather", "exclude_session_id": "s2"},
        )
        assert res.status_code == 200
        payload = res.json()
        assert [item["session_id"] for item in payload] == ["s1"]

    async def test_search_excludes_sessions_owned_by_another_principal(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("owned", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.add_message("owned", "user", "Need a weather briefing")
        await sm.get_or_create("foreign", owner_principal_id="operator:other")
        await sm.add_message("foreign", "user", "Need a weather briefing")

        res = await client.get("/api/sessions/search", params={"q": "weather"})

        assert res.status_code == 200
        assert [item["session_id"] for item in res.json()] == ["owned"]

    async def test_search_rejects_whitespace_only_query(self, client, async_db):
        res = await client.get("/api/sessions/search", params={"q": "   "})

        assert res.status_code == 422


class TestGetMessages:
    async def test_success(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("s1", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.add_message("s1", "user", "hello")
        res = await client.get("/api/sessions/s1/messages")
        assert res.status_code == 200
        msgs = res.json()
        assert len(msgs) == 1
        assert msgs[0]["content"] == "hello"

    async def test_not_found(self, client):
        res = await client.get("/api/sessions/nonexistent/messages")
        assert res.status_code == 404


class TestGetTodos:
    async def test_success(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("s1", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.replace_todos("s1", [{"content": "Ship Wave 1", "completed": False}])
        res = await client.get("/api/sessions/s1/todos")
        assert res.status_code == 200
        todos = res.json()
        assert len(todos) == 1
        assert todos[0]["content"] == "Ship Wave 1"

    async def test_not_found(self, client):
        res = await client.get("/api/sessions/nonexistent/todos")
        assert res.status_code == 404


class TestUpdateTitle:
    async def test_success(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("s1", owner_principal_id=_TEST_OPERATOR_ID)
        res = await client.patch(
            "/api/sessions/s1",
            json={"title": "New Title"},
        )
        assert res.status_code == 200

    async def test_not_found(self, client):
        res = await client.patch(
            "/api/sessions/nonexistent",
            json={"title": "Nope"},
        )
        assert res.status_code == 404


class TestDeleteSession:
    async def test_success(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("s1", owner_principal_id=_TEST_OPERATOR_ID)
        res = await client.delete("/api/sessions/s1")
        assert res.status_code == 200

    async def test_success_stops_session_owned_processes(self, client, async_db, session_operator):
        script_path = Path(settings.workspace_dir) / "session_owned_process.py"
        script_path.write_text(
            "import time\nprint('session-owned', flush=True)\ntime.sleep(30)\n",
            encoding="utf-8",
        )

        sm = SessionManager()
        await sm.get_or_create("s1", owner_principal_id=_TEST_OPERATOR_ID)

        tokens = set_runtime_context("s1", "high_risk", trust_principal=session_operator.principal)
        try:
            started = start_process(command="python3", args_json=f'["{script_path.name}"]')
            process_id = started.split("process=")[1].split(",")[0]
            payload = next(
                process
                for process in process_runtime_manager.list_processes()
                if process["process_id"] == process_id
            )
        finally:
            reset_runtime_context(tokens)

        res = await client.delete("/api/sessions/s1")

        assert res.status_code == 200
        assert not Path(payload["output_path"]).exists()
        assert process_runtime_manager.read_process_output(process_id) is None
        with pytest.raises(ProcessLookupError):
            os.kill(payload["pid"], 0)
        script_path.unlink(missing_ok=True)

    async def test_not_found(self, client):
        res = await client.delete("/api/sessions/nonexistent")
        assert res.status_code == 404


class TestGetSessionContextState:
    async def test_returns_typed_context_state_and_graph_without_llm_calls(self, client, async_db, monkeypatch):
        from src.agent import context_window

        def _fail_llm(*args, **kwargs):
            raise AssertionError("context-state endpoint must never call LLM inference")

        monkeypatch.setattr(context_window, "completion_with_fallback_sync", _fail_llm)

        sm = SessionManager()
        await sm.get_or_create("s-ctx", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.add_message("s-ctx", "user", "Goal: build self-context in backend/src/agent/self_context.py for #1754")
        await sm.add_message("s-ctx", "assistant", "Decision: we will use lossless span references")
        await sm.add_message("s-ctx", "user", "Constraint: must not call any LLM during inspection")

        res = await client.get("/api/sessions/s-ctx/context-state")
        assert res.status_code == 200
        assert res.headers.get("cache-control") == "no-store"

        payload = res.json()
        assert payload["session_id"] == "s-ctx"
        assert payload["token_budget"] > 0
        assert payload["estimated_tokens"] > 0
        assert payload["active_turn_count"] == 3
        assert payload["folded_turn_count"] == 0
        assert payload["total_turn_count"] == 3
        assert isinstance(payload["graph"]["nodes"], list)
        node_kinds = {node["kind"] for node in payload["graph"]["nodes"]}
        assert {"goal", "decision", "constraint", "artifact_ref"}.issubset(node_kinds)
        assert payload["folded_spans"] == []
        assert len(payload["blocks"]) >= 3

    async def test_folds_older_turns_when_token_budget_is_tight(self, client, async_db, monkeypatch):
        from src.agent import context_window

        def _fail_llm(*args, **kwargs):
            raise AssertionError("context-state endpoint must never call LLM inference")

        monkeypatch.setattr(context_window, "completion_with_fallback_sync", _fail_llm)
        monkeypatch.setattr(settings, "context_window_keep_first", 1)
        monkeypatch.setattr(settings, "context_window_keep_recent", 2)

        sm = SessionManager()
        await sm.get_or_create("s-fold", owner_principal_id=_TEST_OPERATOR_ID)
        for idx in range(8):
            await sm.add_message(
                "s-fold",
                "user" if idx % 2 == 0 else "assistant",
                f"Turn {idx}: " + ("long session payload " * 40),
            )

        res = await client.get("/api/sessions/s-fold/context-state", params={"token_budget": 128})
        assert res.status_code == 200
        payload = res.json()
        assert payload["token_budget"] == 128
        assert payload["folded_turn_count"] == 5
        assert payload["active_turn_count"] == 3
        assert len(payload["folded_spans"]) == 1
        assert payload["folded_spans"][0]["turn_count"] == 5
        assert len(payload["folded_spans"][0]["message_ids"]) == 5

    async def test_not_found_returns_404(self, client):
        res = await client.get("/api/sessions/nonexistent/context-state")
        assert res.status_code == 404

    async def test_foreign_session_returns_403(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("foreign-ctx", owner_principal_id="operator:other")
        res = await client.get("/api/sessions/foreign-ctx/context-state")
        assert res.status_code == 403
        assert res.json()["detail"]["code"] == "session_owner_forbidden"

    async def test_unauthenticated_request_fails_closed(self, client, async_db):
        sm = SessionManager()
        await sm.get_or_create("s-auth", owner_principal_id=_TEST_OPERATOR_ID)
        client.cookies.clear()
        res = await client.get("/api/sessions/s-auth/context-state")
        assert res.status_code == 401

    async def test_redacts_secrets_before_truncation_without_prefix_leak(self, client, async_db, monkeypatch):
        from cryptography.fernet import Fernet
        from src.db.models import Secret

        key = Fernet.generate_key().decode()
        monkeypatch.setattr(settings, "vault_encryption_key", key)
        monkeypatch.setattr(settings, "context_window_keep_first", 1)
        monkeypatch.setattr(settings, "context_window_keep_recent", 1)

        # 40-char secret positioned so it straddles the 160/180-char truncation boundary
        secret_value = "sk-live-boundary-secret-0123456789abcdef"
        assert len(secret_value) == 40
        secret_prefix = secret_value[:16]

        async with async_db() as db:
            db.add(
                Secret(
                    key="boundary_api_key",
                    encrypted_value=Fernet(key.encode()).encrypt(secret_value.encode()).decode(),
                )
            )
            await db.commit()

        # Place secret at char ~158 of the Goal summary so pre-redaction truncation would slice it
        padding = "x" * 152
        sm = SessionManager()
        await sm.get_or_create("s-secret", owner_principal_id=_TEST_OPERATOR_ID)
        await sm.add_message("s-secret", "user", f"Goal: {padding} {secret_value} tail")
        for idx in range(5):
            await sm.add_message(
                "s-secret",
                "assistant",
                f"Turn {idx}: {padding} {secret_value} " + ("pad " * 40),
            )
        await sm.add_message("s-secret", "user", f"Confirm {secret_value} rotated")

        res = await client.get("/api/sessions/s-secret/context-state", params={"token_budget": 128})
        assert res.status_code == 200
        raw_body = res.text
        assert secret_value not in raw_body
        assert secret_prefix not in raw_body
        assert "[redacted secret]" in raw_body


@pytest.mark.parametrize("owner", [None, "operator:other"])
async def test_ownerless_and_foreign_session_endpoints_remain_forbidden(client, async_db, owner):
    sm = SessionManager()
    await sm.get_or_create("protected", owner_principal_id=owner)
    for method, path, body in (
        ("GET", "/api/sessions/protected/messages", None),
        ("GET", "/api/sessions/protected/todos", None),
        ("GET", "/api/sessions/protected/context-state", None),
        ("PATCH", "/api/sessions/protected", {"title": "Forbidden edit"}),
        ("DELETE", "/api/sessions/protected", None),
    ):
        response = await client.request(method, path, json=body)
        assert response.status_code == 403
    async with async_db() as db:
        assert await db.get(Session, "protected") is not None

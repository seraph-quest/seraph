import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from config.settings import settings
from src.agent.exceptions import ClarificationRequired
from src.agent.direct_chat import should_use_direct_local_chat
from src.agent.session import session_manager
from src.approval.exceptions import ApprovalRequired
from src.api.chat import ChatAuthorityError, _bind_chat_principal
from src.audit.repository import audit_repository
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.vault.repository import vault_repository
from src.model_fabric import NoCompliantModelRouteError
from tests.support.sync import within


@pytest.mark.asyncio
class TestChatAPI:
    @pytest.fixture(autouse=True)
    def _bind_test_operator_principal(self, monkeypatch):
        monkeypatch.setattr(
            "src.api.chat.get_current_trust_principal",
            lambda: TrustPrincipal(
                principal_id="operator:test",
                principal_type=PrincipalType.OPERATOR,
                grants=(AuthorityGrant.MODEL_INFERENCE,),
            ),
        )

    @pytest.fixture(autouse=True)
    def _disable_direct_local_chat_by_default(self, monkeypatch):
        monkeypatch.setattr(
            "src.api.chat.should_use_direct_local_chat",
            lambda *args, **kwargs: False,
        )

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_an_approval_mode_change_reaches_the_next_turn_of_an_owner_with_a_context(
        self, mock_onboarding, mock_search, client,
    ):
        """The owner's context was stored while approvals were off; chat then asks for approval again."""
        from src.approval.runtime import get_current_approval_mode

        seen = []
        mock_onboarding.return_value.run.side_effect = lambda _message: seen.append(get_current_approval_mode()) or "ok"
        assert (await client.put("/api/settings/approval-mode", json={"mode": "off"})).status_code == 200
        assert (await client.post("/api/observer/refresh")).json()["approval_mode"] == "off"
        assert (await client.post("/api/chat", json={"message": "Hello"})).status_code == 200
        assert (await client.put("/api/settings/approval-mode", json={"mode": "high_risk"})).status_code == 200
        assert (await client.post("/api/chat", json={"message": "Hello"})).status_code == 200
        assert (await client.post("/api/observer/refresh")).json()["approval_mode"] == "high_risk"
        assert seen == ["off", "high_risk"]

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.build_agent")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_success(self, mock_onboarding, mock_create_agent, mock_search, client):
        mock_agent = MagicMock()
        mock_agent.run.return_value = "Hello! I'm Seraph."
        mock_onboarding.return_value = mock_agent

        response = await client.post("/api/chat", json={"message": "Hello"})
        assert response.status_code == 200
        mock_onboarding.assert_called_once_with("Hello")
        data = response.json()
        assert data["response"] == "Hello! I'm Seraph."
        assert "session_id" in data

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "agent_run_succeeded"
            and event["tool_name"] == "onboarding_agent"
            and event["details"]["transport"] == "rest"
            for event in events
        )

    @patch("src.api.chat.run_direct_local_chat")
    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_onboarding_bare_domain_uses_agent_path(
        self,
        mock_onboarding,
        mock_search,
        mock_direct_chat,
        monkeypatch,
        client,
    ):
        monkeypatch.setattr("src.api.chat.should_use_direct_local_chat", should_use_direct_local_chat)
        mock_agent = MagicMock()
        mock_agent.run.return_value = "I reviewed your site and saved the relevant priorities."
        mock_onboarding.return_value = mock_agent

        with (
            patch.object(settings, "local_model", "openai/local-gemma"),
            patch.object(settings, "local_llm_api_base", "http://127.0.0.1:8000/v1"),
            patch.object(settings, "runtime_profile_preferences", "onboarding_agent=local-gemma-chat-thinking"),
        ):
            response = await client.post("/api/chat", json={"message": "natgurlain.com"})

        assert response.status_code == 200
        mock_onboarding.assert_called_once_with("natgurlain.com")
        mock_agent.run.assert_called_once_with("natgurlain.com")
        mock_direct_chat.assert_not_called()

    @patch("src.api.chat.run_direct_local_chat")
    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_onboarding_website_intent_uses_agent_path(
        self,
        mock_onboarding,
        mock_search,
        mock_direct_chat,
        monkeypatch,
        client,
    ):
        monkeypatch.setattr("src.api.chat.should_use_direct_local_chat", should_use_direct_local_chat)
        mock_agent = MagicMock()
        mock_agent.run.return_value = "Which exact page should I inspect?"
        mock_onboarding.return_value = mock_agent

        with (
            patch.object(settings, "local_model", "openai/local-gemma"),
            patch.object(settings, "local_llm_api_base", "http://127.0.0.1:8000/v1"),
            patch.object(settings, "runtime_profile_preferences", "onboarding_agent=local-gemma-chat-thinking"),
        ):
            response = await client.post(
                "/api/chat",
                json={"message": "Check the website and get the goals from it"},
            )

        assert response.status_code == 200
        mock_onboarding.assert_called_once_with("Check the website and get the goals from it")
        mock_agent.run.assert_called_once_with("Check the website and get the goals from it")
        mock_direct_chat.assert_not_called()

    @patch("src.api.chat.direct_local_chat_route_error", new_callable=AsyncMock)
    @patch("src.api.chat.should_use_direct_local_chat", return_value=True)
    @patch("src.api.chat.run_direct_local_chat", return_value="Hello. What should I call you?")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_onboarding_hello_can_use_direct_openrouter_path(
        self,
        mock_onboarding,
        mock_direct_chat,
        mock_should_use_direct,
        mock_route_error,
        client,
    ):
        mock_route_error.return_value = None
        response = await client.post("/api/chat", json={"message": "Hello"})

        assert response.status_code == 200
        assert response.json()["response"] == "Hello. What should I call you?"
        mock_should_use_direct.assert_called_once()
        mock_route_error.assert_awaited_once()
        mock_direct_chat.assert_awaited_once()
        mock_onboarding.assert_not_called()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "agent_run_succeeded"
            and event["tool_name"] == "onboarding_agent"
            and event["details"]["runtime"] == "direct-openrouter-chat"
            for event in events
        )

    @patch("src.api.chat.direct_local_chat_route_error", new_callable=AsyncMock)
    @patch("src.api.chat.should_use_direct_local_chat", return_value=True)
    @patch("src.api.chat.run_direct_local_chat")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_direct_openrouter_preflight_failure_returns_operator_error(
        self,
        mock_onboarding,
        mock_direct_chat,
        mock_should_use_direct,
        mock_route_error,
        client,
    ):
        mock_route_error.return_value = (
            "Local chat runtime is unreachable from the Seraph backend at http://192.168.1.26:8001. "
            "Health endpoint http://192.168.1.26:8001/health/chat reported chat proxy connect_error."
        )

        response = await client.post("/api/chat", json={"message": "Hello"})

        assert response.status_code == 503
        detail = response.json()["detail"]
        assert "Local chat runtime is unreachable" in detail
        assert "health/chat" in detail
        assert "LiteLLM" not in detail
        mock_should_use_direct.assert_called_once()
        mock_route_error.assert_awaited_once()
        mock_direct_chat.assert_not_called()
        mock_onboarding.assert_not_called()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "agent_run_failed"
            and event["tool_name"] == "onboarding_agent"
            and event["details"]["runtime"] == "direct-openrouter-chat"
            and event["details"]["failure_stage"] == "route_preflight"
            for event in events
        )

    @patch("src.api.chat.direct_local_chat_route_error", new_callable=AsyncMock)
    @patch("src.api.chat.should_use_direct_local_chat", return_value=True)
    @patch("src.api.chat.run_direct_local_chat", new_callable=AsyncMock)
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_direct_openrouter_no_compliant_route_is_blocked_before_provider_contact(
        self,
        mock_onboarding,
        mock_direct_chat,
        mock_should_use_direct,
        mock_route_error,
        client,
    ):
        mock_route_error.return_value = None
        mock_direct_chat.side_effect = NoCompliantModelRouteError()

        response = await client.post("/api/chat", json={"message": "Hello"})

        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail["code"] == "no_compliant_route"
        assert detail["remote_outcome"] == "not_contacted"
        assert detail["retry_required"] is False
        assert "Nothing was sent." in detail["message"]
        mock_should_use_direct.assert_called_once()
        mock_route_error.assert_awaited_once()
        mock_direct_chat.assert_awaited_once()
        mock_onboarding.assert_not_called()

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "agent_run_blocked"
            and event["tool_name"] == "onboarding_agent"
            and event["details"]["runtime"] == "direct-openrouter-chat"
            and event["details"]["failure_stage"] == "route_preflight"
            and event["details"]["remote_outcome"] == "not_contacted"
            for event in events
        )

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_agent_no_compliant_route_is_blocked_before_provider_contact(
        self,
        mock_onboarding,
        mock_search,
        client,
    ):
        mock_agent = MagicMock()
        mock_agent.run.side_effect = NoCompliantModelRouteError(("proof_expired:tool_use",))
        mock_onboarding.return_value = mock_agent

        response = await client.post("/api/chat", json={"message": "Inspect my priorities"})

        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail["code"] == "no_compliant_route"
        assert detail["route_reason"] == "proof_expired:tool_use"
        assert detail["recovery_action"] == "prove_route"
        assert detail["message"] == "Chat needs one quick test first. Nothing was sent."
        assert detail["remote_outcome"] == "not_contacted"
        assert detail["retry_required"] is False
        assert "Nothing was sent." in detail["message"]
        mock_agent.run.assert_called_once_with("Inspect my priorities")

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "agent_run_blocked"
            and event["tool_name"] == "onboarding_agent"
            and event["details"]["runtime"] == "openrouter-agent"
            and event["details"]["remote_outcome"] == "not_contacted"
            for event in events
        )

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_agent_mid_turn_route_block_reports_earlier_provider_contact(
        self,
        mock_onboarding,
        mock_search,
        client,
    ):
        from smolagents.utils import AgentGenerationError
        from src.llm_runtime import _note_provider_contact

        def _run(_message):
            # Step 1 reached the provider transport; step 2 is then denied.
            _note_provider_contact()
            try:
                raise NoCompliantModelRouteError(("proof_expired:tool_use",))
            except NoCompliantModelRouteError as exc:
                raise AgentGenerationError("Error in generating model output", MagicMock()) from exc

        mock_agent = MagicMock()
        mock_agent.run.side_effect = _run
        mock_onboarding.return_value = mock_agent

        response = await client.post("/api/chat", json={"message": "Inspect my priorities"})

        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail["route_reason"] == "proof_expired:tool_use"
        assert detail["remote_outcome"] == "contacted_before_block"
        assert detail["retry_required"] is False
        assert "Nothing was sent." not in detail["message"]
        assert "Earlier steps of this turn had already called the model" in detail["message"]

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "agent_run_blocked"
            and event["details"]["runtime"] == "openrouter-agent"
            and event["details"]["failure_stage"] == "mid_turn_route"
            and event["details"]["remote_outcome"] == "contacted_before_block"
            for event in events
        )

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.build_agent")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_with_session(self, mock_onboarding, mock_create_agent, mock_search, client):
        mock_agent = MagicMock()
        mock_agent.run.return_value = "Response 1"
        mock_onboarding.return_value = mock_agent

        r1 = await client.post("/api/chat", json={"message": "Hi"})
        session_id = r1.json()["session_id"]

        mock_agent.run.return_value = "Response 2"
        r2 = await client.post(
            "/api/chat", json={"message": "Follow up", "session_id": session_id}
        )
        assert r2.json()["session_id"] == session_id

    # #1197: on the old single shared StaticPool connection, the accepted
    # turn's tracked memory consolidation checking in could roll back this
    # request's flushed audit row. Every test database is now a per-test file
    # with one connection per session, as in production (#1239, #1222), so the "file"
    # parameter below is only the retired spelling of the default.
    @pytest.mark.parametrize("async_db", ["file"], indirect=True)
    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_ingress_rejects_duplicate_before_model_dispatch(
        self,
        mock_onboarding,
        mock_search,
        client,
    ):
        mock_agent = MagicMock()
        mock_agent.run.return_value = "One response"
        mock_onboarding.return_value = mock_agent
        payload = {
            "message": "Retry-safe message",
            "message_id": "rest-retry-1",
            "idempotency_key": "rest-retry-1",
        }

        first = await client.post("/api/chat", json=payload)
        assert first.status_code == 200
        payload["session_id"] = first.json()["session_id"]
        second = await client.post("/api/chat", json=payload)

        assert second.status_code == 409
        duplicate_detail = second.json()["detail"]
        assert duplicate_detail["code"] == "chat_message_duplicate"
        assert duplicate_detail["message_id"]
        assert duplicate_detail["session_id"] == duplicate_detail["conversation_id"] == duplicate_detail["thread_id"] == payload["session_id"]
        assert duplicate_detail["continuity"]["message_id"] == duplicate_detail["message_id"]
        assert duplicate_detail["continuity"]["content_digest"]
        assert "Retry-safe message" not in json.dumps(duplicate_detail)
        mock_agent.run.assert_called_once_with("Retry-safe message")

        session_id = first.json()["session_id"]
        history = await client.get(f"/api/sessions/{session_id}/messages")
        assert history.status_code == 200
        user_messages = [item for item in history.json() if item["role"] == "user"]
        assert len(user_messages) == 1
        ingress = user_messages[0]["metadata"]["ingress"]
        assert ingress["schema_version"] == "seraph.chat.message.v1"
        assert ingress["message_id"] == duplicate_detail["message_id"]
        assert ingress["client_message_id"] == "rest-retry-1"
        assert ingress["idempotency_key"].startswith("sha256:")
        assert ingress["idempotency_key_digest"] != "rest-retry-1"
        assert ingress["principal_id"]
        assert ingress["device_id"].startswith("web-operator-session:")
        assert "Retry-safe message" not in json.dumps(ingress)

        events = await audit_repository.list_events(limit=20, session_id=session_id)
        statuses = {
            event["details"]["status"]
            for event in events
            if event["event_type"] == "chat_message_ingress"
        }
        assert {"accepted", "duplicate_rejected"}.issubset(statuses)

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_concurrent_duplicates_reach_the_model_exactly_once(
        self,
        mock_onboarding,
        mock_search,
        client,
        monkeypatch,
    ):
        """Every duplicate passes the "not seen yet" read before any row is written (#1137)."""
        mock_agent = MagicMock()
        mock_agent.run.return_value = "One response"
        mock_onboarding.return_value = mock_agent
        opened = await client.post("/api/chat", json={"message": "Open the session", "message_id": "open-1"})
        assert opened.status_code == 200
        mock_agent.run.reset_mock()
        session_id = opened.json()["session_id"]
        requests, arrived, all_arrived = 6, [], asyncio.Event()
        add_message = session_manager.add_message

        async def add_after_every_read(session, role, *args, **kwargs):
            if role == "user":
                arrived.append(session)
                if len(arrived) == requests:
                    all_arrived.set()
                await within(all_arrived.wait(), what="every duplicate reaching the reservation")
            return await add_message(session, role, *args, **kwargs)

        monkeypatch.setattr(session_manager, "add_message", add_after_every_read)
        payload = {"message": "Send once", "message_id": "concurrent-1", "session_id": session_id}
        with patch("src.observer.manager.context_manager.update_last_interaction") as user_was_active:
            responses = await asyncio.gather(*(client.post("/api/chat", json=payload) for _ in range(requests)))
        user_was_active.assert_called_once_with()  # for the admitted request only

        assert sorted(response.status_code for response in responses) == [200] + [409] * (requests - 1)
        assert {response.json()["detail"]["code"] for response in responses if response.status_code == 409} == {
            "chat_message_duplicate"}
        mock_agent.run.assert_called_once_with("Send once")
        history = (await client.get(f"/api/sessions/{session_id}/messages")).json()
        assert [item["content"] for item in history if item["role"] == "user"] == ["Open the session", "Send once"]

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.create_onboarding_agent")
    @patch("src.api.chat.log_chat_ingress_event", new_callable=AsyncMock)
    async def test_chat_ingress_rejects_ambiguous_dual_identity_before_effects(
        self,
        mock_log_ingress,
        mock_onboarding,
        mock_search,
        client,
    ):
        response = await client.post(
            "/api/chat",
            json={
                "message": "Do not reserve this",
                "message_id": "client-message-1",
                "idempotency_key": "rest-retry-1",
            },
        )

        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "chat_message_identity_conflict"
        mock_onboarding.assert_not_called()
        mock_log_ingress.assert_not_awaited()

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_ingress_rejects_identity_conflict_and_unknown_session(
        self,
        mock_onboarding,
        mock_search,
        client,
    ):
        mock_agent = MagicMock()
        mock_agent.run.return_value = "One response"
        mock_onboarding.return_value = mock_agent
        first = await client.post(
            "/api/chat",
            json={"message": "Original", "idempotency_key": "same-key"},
        )
        assert first.status_code == 200
        conflict = await client.post(
            "/api/chat",
            json={
                "message": "Changed",
                "session_id": first.json()["session_id"],
                "idempotency_key": "same-key",
            },
        )
        unknown = await client.post(
            "/api/chat",
            json={
                "message": "Unknown session must fail",
                "session_id": "unknown-ingress-session",
                "idempotency_key": "unknown-key",
            },
        )

        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "chat_message_identity_conflict"
        assert unknown.status_code == 404
        assert unknown.json()["detail"]["code"] == "chat_session_not_found"
        mock_agent.run.assert_called_once_with("Original")

    @pytest.mark.parametrize("message", ["", " \t "])
    async def test_chat_empty_message(self, message, client):
        response = await client.post("/api/chat", json={"message": message})
        assert response.status_code == 422

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.build_agent")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_agent_error(self, mock_onboarding, mock_create_agent, mock_search, client):
        mock_agent = MagicMock()
        mock_agent.run.side_effect = RuntimeError("LLM failure")
        mock_onboarding.return_value = mock_agent

        response = await client.post("/api/chat", json={"message": "Hello"})
        assert response.status_code == 500

        events = await audit_repository.list_events(limit=10)
        assert any(
            event["event_type"] == "agent_run_failed"
            and event["tool_name"] == "onboarding_agent"
            and event["details"]["transport"] == "rest"
            for event in events
        )

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.build_agent")
    @patch("src.api.chat.create_onboarding_agent")
    @patch("src.api.chat.approval_repository.merge_details")
    async def test_chat_approval_required(self, mock_merge_details, mock_onboarding, mock_create_agent, mock_search, client):
        # A mocked agent.run hides how a real agent loop treats tool exceptions;
        # tests/test_agent_control_flow_propagation.py drives a real agent (#1107).
        mock_agent = MagicMock()
        mock_agent.run.side_effect = ApprovalRequired(
            approval_id="approval-123",
            session_id="s1",
            tool_name="shell_execute",
            risk_level="high",
            summary="Calling tool: shell_execute({\"code\": \"[redacted]\"})",
        )
        mock_onboarding.return_value = mock_agent

        response = await client.post("/api/chat", json={"message": "Run this"})
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["type"] == "approval_required"
        assert detail["approval_id"] == "approval-123"
        assert detail["tool_name"] == "shell_execute"
        mock_merge_details.assert_awaited_once_with("approval-123", {"resume_message": "Run this"})

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.build_agent")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_clarification_required(self, mock_onboarding, mock_create_agent, mock_search, client):
        # Mocked agent.run; the real-agent path is in test_agent_control_flow_propagation.py (#1107).
        mock_agent = MagicMock()
        mock_agent.run.side_effect = ClarificationRequired(
            question="Which city should I check?",
            reason="Weather depends on location.",
            options=["Wroclaw", "Warsaw"],
        )
        mock_onboarding.return_value = mock_agent

        response = await client.post("/api/chat", json={"message": "What is the weather?"})
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["type"] == "clarification_required"
        assert isinstance(detail["session_id"], str)
        assert detail["question"] == "Which city should I check?"
        assert detail["reason"] == "Weather depends on location."
        assert detail["options"] == ["Wroclaw", "Warsaw"]
        assert "Which city should I check?" in detail["message"]

        session_id = detail["session_id"]
        history = await client.get(f"/api/sessions/{session_id}/messages")
        assert history.status_code == 200
        messages = history.json()
        assert messages[-1]["metadata"]["display_role"] == "clarification"
        assert messages[-1]["metadata"]["options"] == ["Wroclaw", "Warsaw"]

    @patch("src.memory.vector_store.search_formatted", return_value="")
    @patch("src.api.chat.build_agent")
    @patch("src.api.chat.create_onboarding_agent")
    async def test_chat_redacts_secrets_in_response(self, mock_onboarding, mock_create_agent, mock_search, client):
        await vault_repository.store("github_token", "super-secret-token")
        mock_agent = MagicMock()
        mock_agent.run.return_value = "The token is super-secret-token"
        mock_onboarding.return_value = mock_agent

        response = await client.post("/api/chat", json={"message": "Hello"})
        assert response.status_code == 200
        assert response.json()["response"] == "The token is [redacted secret]"

    async def test_chat_principal_is_bound_to_server_session(self):
        principal = TrustPrincipal(
            principal_id="operator:test",
            principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.MODEL_INFERENCE,),
        )
        with patch("src.api.chat.get_current_trust_principal", return_value=principal):
            bound = _bind_chat_principal("session-from-server")

        assert bound.principal_id == principal.principal_id
        assert bound.authenticated is True
        assert bound.session_id == "session-from-server"
        assert bound.grants == (AuthorityGrant.MODEL_INFERENCE,)

    async def test_chat_principal_missing_or_forged_fails_closed(self):
        with patch("src.api.chat.get_current_trust_principal", return_value=None):
            with pytest.raises(ChatAuthorityError, match="Sign in to Seraph before you chat.") as missing:
                _bind_chat_principal("session-from-server")
        assert missing.value.message == "Sign in to Seraph before you chat."
        assert missing.value.status_code == 401
        assert missing.value.code == "chat_authentication_required"

        forged = TrustPrincipal(
            principal_id="operator:forged",
            principal_type=PrincipalType.OPERATOR,
            grants=(AuthorityGrant.MODEL_INFERENCE,),
            session_id="different-session",
        )
        with patch("src.api.chat.get_current_trust_principal", return_value=forged):
            with pytest.raises(Exception, match="not bound to this session"):
                _bind_chat_principal("session-from-server")


@pytest.mark.asyncio
class TestHealthEndpoint:
    async def test_health(self, client):
        response = await client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

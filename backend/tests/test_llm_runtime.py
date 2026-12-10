"""Tests for shared LLM runtime configuration and fallback behavior."""

import json
import time
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from smolagents.models import ChatMessage

from config.settings import settings
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.llm_runtime import (
    FallbackLiteLLMModel,
    NoCompliantModelRouteError,
    ProviderProfileConfigurationError,
    _build_routing_decision_details,
    _feedback_snapshot,
    _governed_openai_chat_completion,
    _profile_from_payload,
    _fallback_targets,
    _mark_target_failed,
    _ordered_candidate_targets,
    _reset_target_health,
    build_completion_kwargs,
    build_model_kwargs,
    completion_with_fallback_sync,
    provider_profile_statuses,
    runtime_policy_scores,
)

# Every test here reaches the database (#1222).
pytestmark = pytest.mark.usefixtures("db")


def test_governed_http_transport_does_not_start_after_deadline():
    decision = MagicMock(allowed=True)
    decision.selected = MagicMock(adapter="openai_compatible_chat", endpoint="https://models.example/v1/chat/completions")
    context = MagicMock(deadline_at=99.0)

    with (
        patch("src.llm_runtime.time.time", return_value=100.0),
        patch("httpx.Client") as client,
    ):
        with pytest.raises(TimeoutError, match="model_fabric_deadline_exceeded"):
            _governed_openai_chat_completion(
                decision=decision,
                context=context,
                body={"model": "m", "messages": []},
                api_key=None,
            )

    client.assert_not_called()


def test_governed_http_transport_uses_remaining_deadline_timeout():
    decision = MagicMock(allowed=True)
    decision.selected = MagicMock(adapter="openai_compatible_chat", endpoint="https://models.example/v1/chat/completions")
    context = MagicMock(deadline_at=104.25)
    response = MagicMock(status_code=200)
    response.json.return_value = {
        "choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    }
    client_instance = MagicMock()
    client_instance.__enter__.return_value = client_instance
    client_instance.post.return_value = response

    with (
        patch("src.llm_runtime.time.time", return_value=100.0),
        patch("httpx.Client", return_value=client_instance) as client,
    ):
        result, payload = _governed_openai_chat_completion(
            decision=decision,
            context=context,
            body={"model": "m", "messages": []},
            api_key="secret",
        )

    timeout = client.call_args.kwargs["timeout"]
    assert timeout.read == pytest.approx(4.25)
    assert result.choices[0].message.content == "ok"
    assert payload["usage"]["total_tokens"] == 3
    client_instance.post.assert_called_once_with(
        decision.selected.endpoint,
        headers={"content-type": "application/json", "authorization": "Bearer secret"},
        json={"model": "m", "messages": []},
    )


@pytest.mark.parametrize(
    "api_base",
    [
        "https://user:secret@models.example/v1",
        "https://models.example/v1?token=secret",
        "https://models.example/v1#secret",
        "not-a-url",
    ],
)
def test_legacy_profile_ingestion_rejects_unsafe_api_base(api_base):
    assert _profile_from_payload(
        "unsafe",
        {
            "provider_kind": "openai_compatible",
            "model": "openai/model",
            "api_base": api_base,
            "secret_env": "LLM_API_KEY",
        },
    ) is None


def test_legacy_profile_ingestion_rejects_unsafe_cost_source_before_transport():
    assert _profile_from_payload(
        "unsafe-cost-source",
        {
            "provider_kind": "openai_compatible",
            "model": "exact-model",
            "api_base": "https://models.example/v1",
            "keyless": True,
            "capabilities": ["text"],
            "transport_adapter": "openai_compatible_chat",
            "context_window_tokens": 8192,
            "max_output_tokens": 1024,
            "max_latency_ms": 2000,
            "cost_microusd": 100,
            "cost_source": "https://evil.example/pricing?token=secret",
            "cost_source_updated_at": time.time(),
            "task_classes": ["interactive_chat"],
        },
    ) is None


def test_provider_profile_status_does_not_expose_unsafe_legacy_api_base():
    secret = "userinfo-secret"
    with (
        patch.object(settings, "llm_api_base", f"https://operator:{secret}@models.example/v1?x={secret}"),
        patch.object(settings, "llm_provider_profiles", ""),
    ):
        status = next(item for item in provider_profile_statuses() if item["id"] == "openai-compatible")

    assert status["api_base"] == ""
    assert secret not in json.dumps(status)


@pytest.fixture(autouse=True)
def clear_ambient_runtime_profile_preferences(monkeypatch):
    # This module exercises the historical provider-matrix and LiteLLM
    # compatibility helpers.  Canonical production-route enforcement is
    # covered by the dedicated model-fabric and chat suites; keep these
    # synthetic helper tests off that boundary so their explicit fallback
    # and provider-profile assertions remain meaningful.
    from src.model_fabric import caller_context

    monkeypatch.setattr(caller_context, "is_canonical_inference_route", lambda _path: False)
    # Use the same monkeypatch as the per-test opt-in fixtures below: mixing a
    # ``patch.object`` context with a later ``monkeypatch.setattr`` of the same
    # attribute restored them out of order and leaked ``False`` process-wide.
    monkeypatch.setattr(settings, "runtime_profile_preferences", "")
    # These tests exercise the historical provider-matrix and routing
    # compatibility contract.  Active OpenRouter-only behavior has
    # dedicated focused coverage in test_model_fabric_openrouter_policy.
    monkeypatch.setattr(settings, "openrouter_provider_only", False)
    yield


@pytest.fixture
def canonical_openrouter_route(monkeypatch):
    """Opt one test into the active canonical boundary despite the legacy fixture."""
    from src.model_fabric import caller_context

    monkeypatch.setattr(
        caller_context,
        "is_canonical_inference_route",
        lambda path: path in {"chat_agent", "mcp_specialist_calendar"},
    )
    monkeypatch.setattr(settings, "openrouter_provider_only", True)


def test_build_model_kwargs_uses_provider_agnostic_settings():
    with (
        patch.object(settings, "default_model", "openai/gpt-4o-mini"),
        patch.object(settings, "llm_api_key", "test-key"),
        patch.object(settings, "llm_api_base", "http://localhost:11434/v1"),
    ):
        kwargs = build_model_kwargs(temperature=0.4, max_tokens=512)

    assert kwargs["model_id"] == "openai/gpt-4o-mini"
    assert kwargs["api_key"] == "test-key"
    assert kwargs["api_base"] == "http://localhost:11434/v1"
    assert kwargs["temperature"] == 0.4
    assert kwargs["max_tokens"] == 512


def test_default_profile_does_not_attach_provider_scoped_cloud_keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-secret-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with (
        patch.object(settings, "llm_api_key", ""),
        patch.object(settings, "openrouter_api_key", ""),
        patch.object(settings, "openai_api_key", ""),
        patch.object(settings, "anthropic_api_key", ""),
        patch.object(settings, "runtime_profile_preferences", ""),
    ):
        kwargs = build_model_kwargs(temperature=0.4, max_tokens=512)

    assert "api_key" not in kwargs


def test_build_model_kwargs_uses_named_codex_openai_profile_with_reasoning_effort(monkeypatch):
    from litellm.litellm_core_utils.get_llm_provider_logic import get_llm_provider

    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret-key")
    with (
        patch.object(settings, "llm_provider_profiles", ""),
        patch.object(settings, "runtime_profile_preferences", "chat_agent=codex-openai|openrouter"),
        patch.object(settings, "openai_api_key", ""),
        patch.object(settings, "openrouter_api_key", ""),
    ):
        kwargs = build_model_kwargs(
            temperature=0.2,
            max_tokens=256,
            runtime_path="chat_agent",
        )

    assert kwargs["model_id"] == "openai/gpt-5.5"
    assert kwargs["runtime_profile"] == "codex-openai"
    assert kwargs["api_key"] == "openai-secret-key"
    assert kwargs["api_base"] == "https://api.openai.com/v1"
    assert kwargs["reasoning_effort"] == "low"
    _, provider, _, _ = get_llm_provider(
        model=kwargs["model_id"],
        api_base=kwargs["api_base"],
    )
    assert provider == "openai"


def test_build_model_kwargs_supports_gpt55_low_alias_without_encoding_reasoning_in_model(monkeypatch):
    from litellm.litellm_core_utils.get_llm_provider_logic import get_llm_provider

    monkeypatch.setenv("OPENAI_API_KEY", "openai-secret-key")
    with (
        patch.object(settings, "llm_provider_profiles", ""),
        patch.object(settings, "runtime_profile_preferences", "chat_agent=gpt-5.5-low"),
        patch.object(settings, "openai_api_key", ""),
    ):
        kwargs = build_model_kwargs(
            temperature=0.2,
            max_tokens=256,
            runtime_path="chat_agent",
        )

    assert kwargs["model_id"] == "openai/gpt-5.5"
    assert kwargs["runtime_profile"] == "gpt-5.5-low"
    assert kwargs["reasoning_effort"] == "low"
    _, provider, _, _ = get_llm_provider(
        model=kwargs["model_id"],
        api_base=kwargs["api_base"],
    )
    assert provider == "openai"


def test_build_model_kwargs_named_profile_missing_secret_fails_closed(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with (
        patch.object(settings, "llm_provider_profiles", ""),
        patch.object(settings, "runtime_profile_preferences", "chat_agent=gpt-5.5-low"),
        patch.object(settings, "openai_api_key", ""),
    ):
        with pytest.raises(ProviderProfileConfigurationError, match="missing required credential"):
            build_model_kwargs(
                temperature=0.2,
                max_tokens=256,
                runtime_path="chat_agent",
            )


def test_build_model_kwargs_uses_custom_openai_compatible_profile(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "custom-secret-key")
    profile_config = {
        "profiles": {
            "team-router": {
                "provider_kind": "openai_compatible",
                "model": "openai-compatible/team-model",
                "api_base": "https://llm.example.test/v1",
                "env_secret": "LLM_API_KEY",
                "options": {"reasoning_effort": "low"},
                "capabilities": ["reasoning", "tool_use"],
                "cost": "medium",
                "latency": "low",
                "task": "coding",
                "budget": "medium",
                "fallback": ["openai-compatible/team-small"],
                "enabled": True,
                "safety_notes": "team scoped profile",
            }
        }
    }
    with (
        patch.object(settings, "llm_provider_profiles", json.dumps(profile_config)),
        patch.object(settings, "runtime_profile_preferences", "chat_agent=team-router"),
    ):
        kwargs = build_completion_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=256,
            runtime_path="chat_agent",
        )
        statuses = provider_profile_statuses()

    assert kwargs["model"] == "openai-compatible/team-model"
    assert kwargs["api_key"] == "custom-secret-key"
    assert kwargs["api_base"] == "https://llm.example.test/v1"
    assert kwargs["reasoning_effort"] == "low"
    team_profile = next(item for item in statuses if item["id"] == "team-router")
    assert team_profile["secret_configured"] is True
    assert team_profile["env_secret"] == "LLM_API_KEY"
    assert team_profile["capabilities"] == ["reasoning", "tool_use"]
    assert team_profile["cost"] == "medium"
    assert team_profile["latency"] == "low"
    assert team_profile["task"] == "coding"
    assert team_profile["budget"] == "medium"
    assert team_profile["fallback"] == ["openai-compatible/team-small"]
    assert team_profile["fallback_models"] == ["openai-compatible/team-small"]
    assert team_profile["enabled"] is True
    assert team_profile["safety_notes"] == "team scoped profile"


def test_provider_profile_status_redacts_nested_option_secrets(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "custom-secret-key")
    profile_config = {
        "profiles": {
            "team-router": {
                "provider_kind": "openai_compatible",
                "model": "openai-compatible/team-model",
                "api_base": "https://llm.example.test/v1",
                "env_secret": "LLM_API_KEY",
                "options": {
                    "api_key": "inline-secret",
                    "extra_headers": {"Authorization": "Bearer header-secret"},
                    "trace": "custom-secret-key",
                },
            }
        }
    }
    with patch.object(settings, "llm_provider_profiles", json.dumps(profile_config)):
        statuses = provider_profile_statuses()

    team_profile = next(item for item in statuses if item["id"] == "team-router")
    serialized = json.dumps(team_profile)
    assert "inline-secret" not in serialized
    assert "header-secret" not in serialized
    assert "custom-secret-key" not in serialized
    assert team_profile["options"]["api_key"] == "[redacted]"
    assert team_profile["options"]["extra_headers"]["Authorization"] == "[redacted]"
    assert team_profile["options"]["trace"] == "[redacted]"


def test_built_in_profile_statuses_include_expected_operator_profiles(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with (
        patch.object(settings, "llm_provider_profiles", ""),
        patch.object(settings, "openai_api_key", ""),
        patch.object(settings, "anthropic_api_key", ""),
        patch.object(settings, "llm_api_key", ""),
    ):
        profiles = {item["id"]: item for item in provider_profile_statuses()}

    assert {"openrouter", "openai-compatible", "codex-openai", "claude-anthropic", "gpt-5.5-low"} <= profiles.keys()
    assert profiles["codex-openai"]["model"] == "openai/gpt-5.5"
    assert profiles["codex-openai"]["options"] == {"reasoning_effort": "low"}
    assert profiles["codex-openai"]["missing_secret"] is True
    assert profiles["openai-compatible"]["secret_ref"] == "LLM_API_KEY"
    assert all("api_key" not in profile for profile in profiles.values())


def test_built_in_claude_anthropic_profile_resolves_with_litellm(monkeypatch):
    from litellm.litellm_core_utils.get_llm_provider_logic import get_llm_provider

    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-secret-key")
    with (
        patch.object(settings, "llm_provider_profiles", ""),
        patch.object(settings, "runtime_profile_preferences", "chat_agent=claude-anthropic"),
        patch.object(settings, "anthropic_api_key", ""),
    ):
        kwargs = build_model_kwargs(
            temperature=0.2,
            max_tokens=256,
            runtime_path="chat_agent",
        )

    assert kwargs["model_id"] == "anthropic/claude-sonnet-4-20250514"
    assert kwargs["runtime_profile"] == "claude-anthropic"
    assert kwargs["api_key"] == "anthropic-secret-key"
    assert "metadata" not in kwargs
    assert "extra_headers" not in kwargs
    resolved_model, provider, _, _ = get_llm_provider(model=kwargs["model_id"])
    assert resolved_model == "claude-sonnet-4-20250514"
    assert provider == "anthropic"


def test_named_profile_fallback_chain_uses_profile_credentials(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "profile-fallback-secret")
    profile_config = {
        "profiles": {
            "team-router": {
                "provider_kind": "openai_compatible",
                "model": "openai-compatible/team-model",
                "api_base": "https://llm.example.test/v1",
                "secret_env": "LLM_API_KEY",
                "fallback_models": ["team-router-small"],
            },
            "team-router-small": {
                "provider_kind": "openai_compatible",
                "model": "openai-compatible/team-small",
                "api_base": "https://llm.example.test/v1",
                "secret_env": "LLM_API_KEY",
            }
        }
    }
    with (
        patch.object(settings, "llm_provider_profiles", json.dumps(profile_config)),
        patch.object(settings, "runtime_profile_preferences", "chat_agent=team-router"),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", ""),
    ):
        kwargs = build_completion_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=256,
            runtime_path="chat_agent",
        )
        targets = _fallback_targets(
            primary_model_id=kwargs["model"],
            primary_api_base=kwargs["api_base"],
            primary_api_key=kwargs["api_key"],
            primary_profile="team-router",
            runtime_path="chat_agent",
        )

    assert [target["model_id"] for target in targets] == ["openai-compatible/team-small"]
    assert targets[0]["api_key"] == "profile-fallback-secret"
    assert targets[0]["api_base"] == "https://llm.example.test/v1"
    assert targets[0]["source"] == "profile_fallback_chain"


def test_raw_model_profile_fallback_is_excluded_before_governed_transport(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "profile-fallback-secret")
    profile_config = {
        "profiles": {
            "team-router": {
                "provider_kind": "openai_compatible",
                "model": "model-A",
                "api_base": "https://llm.example.test/v1",
                "secret_env": "LLM_API_KEY",
                "fallback_models": ["model-B"],
            }
        }
    }
    with (
        patch.object(settings, "llm_provider_profiles", json.dumps(profile_config)),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", ""),
    ):
        targets = _fallback_targets(
            primary_model_id="model-A",
            primary_api_base="https://llm.example.test/v1",
            primary_api_key="profile-fallback-secret",
            primary_profile="team-router",
            runtime_path="chat_agent",
        )

    assert targets == []


def test_misconfigured_profile_fallback_does_not_block_primary(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "profile-primary-secret")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    profile_config = {
        "profiles": {
            "team-router": {
                "provider_kind": "openai_compatible",
                "model": "openai-compatible/team-model",
                "api_base": "https://llm.example.test/v1",
                "secret_env": "LLM_API_KEY",
                "fallback_models": ["broken-fallback"],
            },
            "broken-fallback": {
                "provider_kind": "openai_compatible",
                "model": "openai-compatible/team-small",
                "api_base": "https://llm.example.test/v1",
                "secret_env": "ANTHROPIC_API_KEY",
            },
        }
    }
    with (
        patch.object(settings, "llm_provider_profiles", json.dumps(profile_config)),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", ""),
    ):
        targets = _fallback_targets(
            primary_model_id="openai-compatible/team-model",
            primary_api_base="https://llm.example.test/v1",
            primary_api_key="profile-primary-secret",
            primary_profile="team-router",
            runtime_path="chat_agent",
        )

    assert targets == []


def test_routing_decision_details_redacts_api_keys(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-test-secret-redaction")
    profile_config = {
        "profiles": {
            "team-router": {
                "provider_kind": "openai_compatible",
                "model": "openai-compatible/team-model",
                "api_base": "https://llm.example.test/v1",
                "secret_env": "LLM_API_KEY",
                "fallback_models": ["openai-compatible/team-small"],
            }
        }
    }
    with (
        patch.object(settings, "llm_provider_profiles", json.dumps(profile_config)),
        patch.object(settings, "runtime_profile_preferences", "chat_agent=team-router"),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", ""),
    ):
        primary_kwargs = build_completion_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=256,
            runtime_path="chat_agent",
        )
        primary_target = {
            "model_id": primary_kwargs["model"],
            "api_base": primary_kwargs["api_base"],
            "api_key": primary_kwargs["api_key"],
            "profile": "team-router",
            "source": "primary",
        }
        fallback_targets = _fallback_targets(
            primary_model_id=primary_kwargs["model"],
            primary_api_base=primary_kwargs["api_base"],
            primary_api_key=primary_kwargs["api_key"],
            primary_profile="team-router",
            runtime_path="chat_agent",
        )
        ordered_targets = _ordered_candidate_targets(
            primary_target=primary_target,
            fallback_targets=fallback_targets,
            runtime_path="chat_agent",
        )
        details = _build_routing_decision_details(
            runtime_path="chat_agent",
            runtime_profile="team-router",
            primary_model=primary_kwargs["model"],
            primary_api_base=primary_kwargs["api_base"],
            primary_api_key=primary_kwargs["api_key"],
            primary_profile="team-router",
            ordered_targets=ordered_targets,
            rerouted=False,
            rerouted_due_to_policy=False,
        )

    serialized = json.dumps(details)
    assert "sk-test-secret-redaction" not in serialized
    assert "route_key" not in serialized
    assert "route_id" in serialized


def test_build_model_kwargs_uses_runtime_model_override():
    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch.object(settings, "default_model", "openrouter/anthropic/claude-sonnet-4"),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
        patch.object(settings, "runtime_model_overrides", "chat_agent=openai/gpt-4.1-mini"),
    ):
        kwargs = build_model_kwargs(
            temperature=0.2,
            max_tokens=256,
            runtime_path="chat_agent",
        )

    assert kwargs["model_id"] == "openai/gpt-4.1-mini"
    assert kwargs["runtime_profile"] == "default"
    assert kwargs["api_key"] == "primary-key"
    assert kwargs["api_base"] == "https://openrouter.ai/api/v1"


def test_fallback_policy_respects_intent_priority_before_config_order():
    with (
        patch.object(settings, "default_model", "openrouter/anthropic/claude-sonnet-4"),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", "openai/gpt-4.1-nano,openai/gpt-4o-mini"),
        patch.object(
            settings,
            "provider_capability_overrides",
            (
                "openai/gpt-4.1-nano=cheap;"
                "openai/gpt-4o-mini=fast|cheap"
            ),
        ),
        patch.object(settings, "runtime_policy_intents", "session_title_generation=fast|cheap"),
    ):
        targets = _fallback_targets(
            runtime_path="session_title_generation",
            primary_model_id="openrouter/anthropic/claude-sonnet-4",
            primary_api_key="primary-key",
            primary_api_base="https://openrouter.ai/api/v1",
        )

    assert [target["model_id"] for target in targets] == [
        "openai/gpt-4o-mini",
        "openai/gpt-4.1-nano",
    ]


def test_runtime_policy_scores_ignores_non_finite_weights():
    with patch.object(
        settings,
        "runtime_policy_scores",
        "session_title_generation=fast:nan|cheap:inf|tool_use:4|reasoning:-1",
    ):
        scores = runtime_policy_scores("session_title_generation")

    assert scores == {"tool_use": 4.0}


def test_build_completion_kwargs_uses_fallback_settings():
    with (
        patch.object(settings, "fallback_model", "llama3.2"),
        patch.object(settings, "fallback_llm_api_key", ""),
        patch.object(settings, "fallback_llm_api_base", "http://127.0.0.1:8000/v1"),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
    ):
        kwargs = build_completion_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=128,
            use_fallback=True,
        )

    assert kwargs["model"] == "llama3.2"
    assert kwargs["api_key"] == "primary-key"
    assert kwargs["api_base"] == "http://127.0.0.1:8000/v1"


def test_build_completion_kwargs_uses_first_model_from_fallback_chain():
    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", "openai/gpt-4o-mini,openai/gpt-4.1-mini"),
        patch.object(settings, "fallback_llm_api_key", ""),
        patch.object(settings, "fallback_llm_api_base", ""),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
    ):
        kwargs = build_completion_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=128,
            use_fallback=True,
        )

    assert kwargs["model"] == "openai/gpt-4o-mini"
    assert kwargs["api_key"] == "primary-key"
    assert kwargs["api_base"] == "https://openrouter.ai/api/v1"


def test_build_completion_kwargs_uses_runtime_fallback_override_chain():
    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", "openai/gpt-4o-mini,openai/gpt-4.1-mini"),
        patch.object(
            settings,
            "runtime_fallback_overrides",
            "session_title_generation=openai/gpt-4.1-mini|openai/gpt-4.1-nano",
        ),
        patch.object(settings, "fallback_llm_api_key", ""),
        patch.object(settings, "fallback_llm_api_base", ""),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
    ):
        kwargs = build_completion_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=128,
            use_fallback=True,
            runtime_path="session_title_generation",
        )

    assert kwargs["model"] == "openai/gpt-4.1-mini"
    assert kwargs["api_key"] == "primary-key"
    assert kwargs["api_base"] == "https://openrouter.ai/api/v1"


def test_build_completion_kwargs_uses_runtime_fallback_override_glob():
    with (
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", "openai/gpt-4o-mini"),
        patch.object(
            settings,
            "runtime_fallback_overrides",
            "mcp_*=openai/gpt-4.1-mini|openai/gpt-4.1-nano",
        ),
        patch.object(settings, "fallback_llm_api_key", ""),
        patch.object(settings, "fallback_llm_api_base", ""),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
    ):
        kwargs = build_completion_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=128,
            use_fallback=True,
            runtime_path="mcp_github_actions",
        )

    assert kwargs["model"] == "openai/gpt-4.1-mini"
    assert kwargs["api_key"] == "primary-key"
    assert kwargs["api_base"] == "https://openrouter.ai/api/v1"


def test_build_completion_kwargs_exact_fallback_override_wins_over_runtime_glob():
    with (
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", "openai/gpt-4o-mini"),
        patch.object(
            settings,
            "runtime_fallback_overrides",
            (
                "mcp_*=openai/gpt-4.1-mini|openai/gpt-4.1-nano;"
                "mcp_github_actions=openai/gpt-4o-mini|openai/gpt-4.1-mini"
            ),
        ),
        patch.object(settings, "fallback_llm_api_key", ""),
        patch.object(settings, "fallback_llm_api_base", ""),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
    ):
        kwargs = build_completion_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=128,
            use_fallback=True,
            runtime_path="mcp_github_actions",
        )

    assert kwargs["model"] == "openai/gpt-4o-mini"
    assert kwargs["api_key"] == "primary-key"
    assert kwargs["api_base"] == "https://openrouter.ai/api/v1"


def test_build_completion_kwargs_uses_runtime_model_override():
    with (
        patch.object(settings, "default_model", "openrouter/anthropic/claude-sonnet-4"),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
        patch.object(
            settings,
            "runtime_model_overrides",
            "session_title_generation=openai/gpt-4.1-mini",
        ),
    ):
        kwargs = build_completion_kwargs(
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.2,
            max_tokens=128,
            runtime_path="session_title_generation",
        )

    assert kwargs["model"] == "openai/gpt-4.1-mini"
    assert kwargs["api_key"] == "primary-key"
    assert kwargs["api_base"] == "https://openrouter.ai/api/v1"


@pytest.mark.openrouter_legacy  # ADR-035: routing/fallback mechanics over historical OpenRouter targets
def test_governed_completion_reauthorizes_fallback_after_primary_failure():
    primary_decision = MagicMock(allowed=True)
    fallback_decision = MagicMock(allowed=True)
    receipt_session = MagicMock()
    receipt_session.finalize = AsyncMock(return_value=None)
    request_context = MagicMock(request_id="request-1")
    fallback_response = MagicMock()

    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch("src.model_fabric.bind_final_inference_payload", side_effect=lambda context, _payload: context),
        patch.object(settings, "default_model", "openrouter/anthropic/claude-sonnet-4"),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
        patch.object(settings, "fallback_model", "llama3.2"),
        patch.object(settings, "fallback_llm_api_base", "http://127.0.0.1:8000/v1"),
        patch(
            "src.llm_runtime._governed_preflight_target",
            side_effect=[
                (primary_decision, ("a" * 64,)),
                (fallback_decision, ("b" * 64,)),
            ],
        ) as preflight,
        patch("src.llm_runtime._new_route_receipt_session", return_value=receipt_session),
        patch(
            "src.llm_runtime._governed_openai_chat_completion",
            side_effect=[RuntimeError("primary down"), (fallback_response, {})],
        ) as transport,
    ):
        result = completion_with_fallback_sync(
            messages=[{"role": "user", "content": "hello"}],
            temperature=0.3,
            max_tokens=256,
            request_context=request_context,
        )

    assert result is fallback_response
    assert preflight.call_count == 2
    assert transport.call_count == 2
    receipt_session.attempt_started.assert_any_call(
        primary_decision,
        capability_proof_hashes=("a" * 64,),
    )
    receipt_session.attempt_started.assert_any_call(
        fallback_decision,
        capability_proof_hashes=("b" * 64,),
    )
    receipt_session.attempt_finished.assert_any_call(
        outcome="failed",
        error_code="transport_failed",
        decision=primary_decision,
        degradation_code="transport_failed",
    )
    receipt_session.attempt_finished.assert_any_call(
        outcome="succeeded",
        error_code=None,
        decision=fallback_decision,
        usage=ANY,
        degradation_code="fallback_used",
    )
    receipt_session.finalize.assert_awaited_once_with(
        outcome="succeeded",
        fallback_reason_code="primary_transport_failed",
        degradation_codes=("fallback_used",),
    )


@pytest.mark.openrouter_legacy  # ADR-035: routing/fallback mechanics over historical OpenRouter targets
def test_governed_fallback_receipt_distinguishes_primary_preflight_rejection():
    primary_denied = MagicMock(
        allowed=False,
        rejections=(MagicMock(reason_code="proof_missing:text"),),
    )
    fallback_decision = MagicMock(allowed=True)
    receipt_session = MagicMock()
    receipt_session.finalize = AsyncMock(return_value=None)
    request_context = MagicMock(request_id="request-1")
    response = MagicMock()

    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch("src.model_fabric.bind_final_inference_payload", side_effect=lambda context, _payload: context),
        patch.object(settings, "default_model", "openrouter/anthropic/claude-sonnet-4"),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
        patch.object(settings, "fallback_model", "llama3.2"),
        patch.object(settings, "fallback_llm_api_base", "http://127.0.0.1:8000/v1"),
        patch(
            "src.llm_runtime._profile_options",
            return_value={"reasoning_effort": "low", "model": "must-not-override"},
        ),
        patch(
            "src.llm_runtime._governed_preflight_target",
            side_effect=[(primary_denied, ()), (fallback_decision, ("b" * 64,))],
        ),
        patch("src.llm_runtime._new_route_receipt_session", return_value=receipt_session),
        patch(
            "src.llm_runtime._governed_openai_chat_completion",
            return_value=(response, {}),
        ) as transport,
    ):
        assert completion_with_fallback_sync(
            messages=[{"role": "user", "content": "hello"}],
            temperature=0.3,
            max_tokens=256,
            request_context=request_context,
        ) is response

    transport.assert_called_once()
    transported_body = transport.call_args.kwargs["body"]
    assert not transported_body["model"].startswith(("openai/", "openrouter/", "ollama/"))
    receipt_session.attempt_finished.assert_called_once_with(
        outcome="succeeded",
        error_code=None,
        decision=fallback_decision,
        usage=ANY,
        degradation_code="preflight_fallback",
    )
    receipt_session.finalize.assert_awaited_once_with(
        outcome="succeeded",
        fallback_reason_code="primary_preflight_rejected",
        degradation_codes=("preflight_fallback",),
    )


@pytest.mark.openrouter_legacy  # ADR-035: routing/fallback mechanics over historical OpenRouter targets
def test_governed_primary_success_finalizes_bound_receipt():
    decision = MagicMock(allowed=True)
    receipt_session = MagicMock()
    receipt_session.finalize = AsyncMock(return_value=None)
    response = MagicMock()
    context = MagicMock(request_id="request-1")

    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch("src.model_fabric.bind_final_inference_payload", side_effect=lambda context, _payload: context),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", ""),
        patch(
            "src.llm_runtime._profile_options",
            return_value={"reasoning_effort": "low", "model": "must-not-override"},
        ),
        patch("src.llm_runtime._governed_preflight_target", return_value=(decision, ("a" * 64,))),
        patch("src.llm_runtime._new_route_receipt_session", return_value=receipt_session),
        patch("src.llm_runtime._governed_openai_chat_completion", return_value=(response, {})) as transport,
    ):
        assert completion_with_fallback_sync(
            messages=[{"role": "user", "content": "hello"}],
            temperature=0.2,
            max_tokens=64,
            request_context=context,
        ) is response

    transport.assert_called_once()
    transported_body = transport.call_args.kwargs["body"]
    assert transported_body["reasoning_effort"] == "low"
    assert transported_body["model"] != "must-not-override"
    assert not transported_body["model"].startswith(("openai/", "openrouter/", "ollama/"))
    receipt_session.attempt_finished.assert_called_once_with(
        outcome="succeeded", error_code=None, decision=decision, usage=ANY
    )
    receipt_session.finalize.assert_awaited_once_with(
        outcome="succeeded", fallback_reason_code=None, degradation_codes=()
    )


def test_governed_all_denied_returns_stable_error_and_zero_transport():
    context = MagicMock(request_id="request-1")
    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", ""),
        patch("src.llm_runtime._governed_preflight_target", return_value=(MagicMock(allowed=False), ())),
        patch("src.llm_runtime._governed_openai_chat_completion") as transport,
        patch(
            "src.model_fabric.persist_denied_route",
            new=AsyncMock(return_value=MagicMock(persisted=True)),
        ) as denied_receipt,
    ):
        with pytest.raises(NoCompliantModelRouteError, match="no_compliant_route"):
            completion_with_fallback_sync(
                messages=[{"role": "user", "content": "hello"}],
                temperature=0.2,
                max_tokens=64,
                request_context=context,
            )

    transport.assert_not_called()
    denied_receipt.assert_awaited_once()


@pytest.mark.parametrize("runtime_path", ["chat_agent", "mcp_specialist_calendar"])
def test_canonical_completion_without_principal_is_zero_legacy_transport(
    runtime_path, canonical_openrouter_route
):
    with (
        patch("src.llm_runtime.get_current_trust_principal", return_value=None),
        patch("litellm.completion") as legacy_transport,
    ):
        with pytest.raises(PermissionError, match="explicit runtime principal"):
            completion_with_fallback_sync(
                messages=[{"role": "user", "content": "hello"}],
                temperature=0.2,
                max_tokens=64,
                runtime_path=runtime_path,
            )

    legacy_transport.assert_not_called()


def test_canonical_completion_builds_context_before_route_selection(canonical_openrouter_route):
    principal = TrustPrincipal(
        principal_id="operator-1",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        session_id="session-1",
    )
    context = MagicMock(request_id="request-1")
    denied = MagicMock(allowed=False, rejections=(MagicMock(reason_code="proof_missing:text"),))
    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch("src.llm_runtime.get_current_trust_principal", return_value=principal),
        patch(
            "src.model_fabric.caller_context.build_canonical_inference_context",
            return_value=context,
        ) as build_context,
        patch("src.model_fabric.bind_final_inference_payload", side_effect=lambda value, _payload: value),
        patch("src.llm_runtime._governed_preflight_target", return_value=(denied, ())),
        patch("src.model_fabric.persist_denied_route", new=AsyncMock(return_value=MagicMock(persisted=True))),
        patch("litellm.completion") as legacy_transport,
    ):
        with pytest.raises(NoCompliantModelRouteError):
            completion_with_fallback_sync(
                messages=[{"role": "user", "content": "hello"}],
                temperature=0.2,
                max_tokens=64,
                runtime_path="chat_agent",
            )

    build_context.assert_called_once()
    legacy_transport.assert_not_called()


@pytest.mark.openrouter_legacy  # ADR-035: routing/fallback mechanics over historical OpenRouter targets
def test_governed_agent_primary_success_finalizes_bound_receipt():
    decision = MagicMock(allowed=True)
    receipt_session = MagicMock(workload="interactive")
    receipt_session.finalize = AsyncMock(return_value=None)
    context = MagicMock(request_id="request-1")
    tool_message = ChatMessage.from_dict(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_primary",
                    "type": "function",
                    "function": {
                        "name": "delegate_task",
                        "arguments": '{"task":"inspect"}',
                    },
                }
            ],
        }
    )
    response = MagicMock()
    response.choices = [MagicMock(message=tool_message)]
    model = FallbackLiteLLMModel(
        model_id="openrouter/anthropic/claude-sonnet-4",
        api_key="primary-key",
        api_base="https://openrouter.ai/api/v1",
        runtime_profile="default",
        runtime_path="chat_agent",
    )

    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch("src.model_fabric.bind_final_inference_payload", side_effect=lambda context, _payload: context),
        patch("src.llm_runtime._governed_preflight_target", return_value=(decision, ("a" * 64,))),
        patch("src.llm_runtime._new_route_receipt_session", return_value=receipt_session),
        patch("src.llm_runtime._governed_openai_chat_completion", return_value=(response, {})) as transport,
    ):
        result = model.generate(
            [{"role": "user", "content": "hello"}],
            request_context=context,
        )

    assert result.content is None
    assert result.tool_calls[0].id == "call_primary"
    assert result.tool_calls[0].function.name == "delegate_task"

    transport.assert_called_once()
    receipt_session.attempt_finished.assert_called_once_with(
        outcome="succeeded", error_code=None, decision=decision, usage=ANY
    )
    receipt_session.finalize.assert_awaited_once_with(
        outcome="succeeded", fallback_reason_code=None, degradation_codes=()
    )


@pytest.mark.openrouter_legacy  # ADR-035: routing/fallback mechanics over historical OpenRouter targets
def test_governed_agent_fallback_preserves_tool_only_response():
    primary_decision = MagicMock(allowed=True)
    fallback_decision = MagicMock(allowed=True)
    context = MagicMock(request_id="request-fallback-tools")
    tool_message = ChatMessage.from_dict(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_fallback",
                    "type": "function",
                    "function": {
                        "name": "delegate_task",
                        "arguments": '{"task":"recover"}',
                    },
                }
            ],
        }
    )
    fallback_response = MagicMock()
    fallback_response.choices = [MagicMock(message=tool_message)]

    with (
        patch.object(settings, "fallback_model", "llama3.2"),
        patch.object(settings, "fallback_models", ""),
        patch.object(settings, "fallback_llm_api_key", ""),
        patch.object(settings, "fallback_llm_api_base", "http://127.0.0.1:11434/v1"),
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch(
            "src.model_fabric.bind_final_inference_payload",
            side_effect=lambda request_context, _payload: request_context,
        ),
        patch(
            "src.llm_runtime._governed_preflight_target",
            side_effect=[(primary_decision, ()), (fallback_decision, ())],
        ),
        patch("src.llm_runtime._new_route_receipt_session", return_value=None),
        patch(
            "src.llm_runtime._governed_openai_chat_completion",
            side_effect=[RuntimeError("primary down"), (fallback_response, {})],
        ) as transport,
    ):
        model = FallbackLiteLLMModel(
            model_id="openrouter/anthropic/claude-sonnet-4",
            api_key="primary-key",
            api_base="https://openrouter.ai/api/v1",
            runtime_profile="default",
            runtime_path="chat_agent",
        )
        result = model.generate(
            [{"role": "user", "content": "use a tool"}],
            request_context=context,
        )

    assert transport.call_count == 2
    assert result.content is None
    assert result.tool_calls[0].id == "call_fallback"
    assert result.tool_calls[0].function.name == "delegate_task"


def test_governed_agent_all_denied_is_zero_transport():
    context = MagicMock(request_id="request-1")
    model = FallbackLiteLLMModel(
        model_id="openrouter/anthropic/claude-sonnet-4",
        api_key="primary-key",
        api_base="https://openrouter.ai/api/v1",
        runtime_profile="default",
        runtime_path="chat_agent",
    )
    with (
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch("src.llm_runtime._can_log_request", return_value=False),
        patch("src.llm_runtime._governed_preflight_target", return_value=(MagicMock(allowed=False), ())),
        patch("src.llm_runtime._governed_openai_chat_completion") as transport,
        patch(
            "src.model_fabric.persist_denied_route",
            new=AsyncMock(return_value=MagicMock(persisted=True)),
        ) as denied_receipt,
    ):
        with pytest.raises(NoCompliantModelRouteError, match="no_compliant_route"):
            model.generate(
                [{"role": "user", "content": "hello"}],
                request_context=context,
            )

    transport.assert_not_called()
    denied_receipt.assert_awaited_once()


def test_feedback_snapshot_expires_stale_failures_from_live_routing_state(async_db):
    _reset_target_health()

    with patch("src.llm_runtime.monotonic", side_effect=[100.0, 100.0, 100.0 + 901.0]):
        _mark_target_failed(
            model_id="openai/gpt-4o-mini",
            api_base="https://api.openai.test/v1",
            api_key="test-key",
            error=RuntimeError("provider timed out"),
        )
        _mark_target_failed(
            model_id="openai/gpt-4o-mini",
            api_base="https://api.openai.test/v1",
            api_key="test-key",
            error=RuntimeError("provider timed out"),
        )
        snapshot = _feedback_snapshot(
            model_id="openai/gpt-4o-mini",
            api_base="https://api.openai.test/v1",
            api_key="test-key",
        )

    assert snapshot["consecutive_failures"] == 0
    assert snapshot["recent_failure_count"] == 0
    assert snapshot["failure_risk_score"] == 0.0
    assert snapshot["production_readiness"] == "ready"
    assert snapshot["feedback_state"] == "clear"
    assert snapshot["last_failure_kind"] is None
    assert snapshot["last_error"] is None


def test_fallback_litellm_model_uses_runtime_fallback_override_chain():
    with (
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", "openai/gpt-4o-mini"),
        patch.object(
            settings,
            "runtime_fallback_overrides",
            "chat_agent=openai/gpt-4.1-mini|openai/gpt-4.1-nano",
        ),
        patch.object(settings, "fallback_llm_api_key", ""),
        patch.object(settings, "fallback_llm_api_base", ""),
    ):
        model = FallbackLiteLLMModel(
            **build_model_kwargs(
                temperature=0.3,
                max_tokens=256,
                runtime_path="chat_agent",
            )
        )

    assert [fallback.model_id for fallback in model._fallback_models] == [
        "openai/gpt-4.1-mini",
        "openai/gpt-4.1-nano",
    ]


def test_fallback_litellm_model_orders_targets_by_weighted_policy_score():
    with (
        patch.object(settings, "default_model", "openrouter/anthropic/claude-sonnet-4"),
        patch.object(settings, "llm_api_key", "primary-key"),
        patch.object(settings, "llm_api_base", "https://openrouter.ai/api/v1"),
        patch.object(settings, "fallback_model", ""),
        patch.object(settings, "fallback_models", "openai/gpt-4o-mini,openai/gpt-4.1-mini"),
        patch.object(
            settings,
            "provider_capability_overrides",
            (
                "openrouter/anthropic/claude-sonnet-4=reasoning|tool_use;"
                "openai/gpt-4o-mini=fast;"
                "openai/gpt-4.1-mini=reasoning|tool_use"
            ),
        ),
        patch.object(settings, "runtime_policy_intents", "chat_agent=fast|reasoning|tool_use"),
        patch.object(
            settings,
            "runtime_policy_scores",
            "chat_agent=fast:6|reasoning:4|tool_use:4",
        ),
    ):
        model = FallbackLiteLLMModel(
            model_id="openrouter/anthropic/claude-sonnet-4",
            api_key="primary-key",
            api_base="https://openrouter.ai/api/v1",
            runtime_profile="default",
            runtime_path="chat_agent",
        )

    assert [fallback.model_id for fallback in model._fallback_models] == [
        "openai/gpt-4.1-mini",
        "openai/gpt-4o-mini",
    ]


def test_build_routing_decision_details_disambiguates_same_model_routes():
    with (
        patch.object(settings, "runtime_policy_intents", ""),
        patch.object(settings, "runtime_policy_requirements", ""),
        patch.object(settings, "runtime_policy_scores", ""),
        patch.object(settings, "runtime_max_cost_tier", "high"),
        patch.object(settings, "runtime_max_latency_tier", "slow"),
        patch.object(settings, "runtime_task_class", "analysis"),
        patch.object(settings, "runtime_max_budget_class", "high"),
        patch("src.llm_runtime._is_target_healthy", return_value=True),
    ):
        details = _build_routing_decision_details(
            runtime_path="session_title_generation",
            runtime_profile="default",
            primary_model="openai/gpt-4o-mini",
            primary_api_base="https://api.primary.example/v1",
            primary_api_key="primary-key",
            primary_profile="default",
            ordered_targets=[
                {
                    "model_id": "openai/gpt-4o-mini",
                    "api_base": "https://api.primary.example/v1",
                    "api_key": "primary-key",
                    "profile": "default",
                    "source": "primary",
                    "live_feedback": _feedback_snapshot(
                        model_id="openai/gpt-4o-mini",
                        api_base="https://api.primary.example/v1",
                        api_key="primary-key",
                    ),
                    "policy_assessment": {
                        "required_policy_intents": [],
                        "matched_required_intents": [],
                        "missing_required_intents": [],
                        "cost_tier": "medium",
                        "latency_tier": "medium",
                        "task_class": "analysis",
                        "budget_class": "standard",
                        "within_cost_guardrail": True,
                        "within_latency_guardrail": True,
                        "required_task_class": "analysis",
                        "matched_task_class": True,
                        "max_budget_class": "high",
                        "within_budget_guardrail": True,
                        "policy_compliant": True,
                    },
                    "priority_components": {
                        "policy_score": 0.0,
                        "capability_priority": (),
                        "capability_gap_count": 0,
                        "capability_gap_penalty": 0.0,
                        "budget_preference_score": 0.0,
                        "preference_score": 0.0,
                        "live_feedback_penalty": 0.0,
                        "health_penalty": 0.0,
                        "guardrail_penalty": 0.0,
                        "compliance_penalty": 0.0,
                        "planning_score": -1.0,
                    },
                },
                {
                    "model_id": "openai/gpt-4o-mini",
                    "api_base": "http://localhost:11434/v1",
                    "api_key": "",
                    "profile": "local",
                    "source": "runtime_profile",
                    "live_feedback": _feedback_snapshot(
                        model_id="openai/gpt-4o-mini",
                        api_base="http://localhost:11434/v1",
                        api_key="",
                    ),
                    "policy_assessment": {
                        "required_policy_intents": [],
                        "matched_required_intents": [],
                        "missing_required_intents": [],
                        "cost_tier": "medium",
                        "latency_tier": "medium",
                        "task_class": "analysis",
                        "budget_class": "standard",
                        "within_cost_guardrail": True,
                        "within_latency_guardrail": True,
                        "required_task_class": "analysis",
                        "matched_task_class": True,
                        "max_budget_class": "high",
                        "within_budget_guardrail": True,
                        "policy_compliant": True,
                    },
                    "priority_components": {
                        "policy_score": 0.0,
                        "capability_priority": (),
                        "capability_gap_count": 0,
                        "capability_gap_penalty": 0.0,
                        "budget_preference_score": 0.0,
                        "preference_score": 1.0,
                        "live_feedback_penalty": 0.0,
                        "health_penalty": 0.0,
                        "guardrail_penalty": 0.0,
                        "compliance_penalty": 0.0,
                        "planning_score": 1.0,
                    },
                },
            ],
            rerouted=False,
            rerouted_due_to_policy=False,
        )

    assert details["selection_policy_mode"] == "retain_primary_until_reroute"
    assert details["planning_winner_model"] == "openai/gpt-4o-mini"
    assert details["planning_winner_profile"] == "local"
    assert details["planning_winner_source"] == "runtime_profile"
    assert details["planning_winner_selected"] is False
    assert details["best_alternate_model"] == "openai/gpt-4o-mini"
    assert details["best_alternate_profile"] == "local"
    assert details["best_alternate_source"] == "runtime_profile"
    assert "openai/gpt-4o-mini (local/runtime_profile)" in details["route_comparison_summary"]
    assert "openai/gpt-4o-mini (default/primary)" in details["route_comparison_summary"]


def test_build_routing_decision_details_marks_legacy_order_when_planning_winner_differs():
    with (
        patch.object(settings, "runtime_policy_intents", ""),
        patch.object(settings, "runtime_policy_requirements", ""),
        patch.object(settings, "runtime_policy_scores", ""),
        patch.object(settings, "runtime_max_cost_tier", "high"),
        patch.object(settings, "runtime_max_latency_tier", "slow"),
        patch.object(settings, "runtime_task_class", "analysis"),
        patch.object(settings, "runtime_max_budget_class", "high"),
        patch("src.llm_runtime._is_target_healthy", return_value=True),
    ):
        details = _build_routing_decision_details(
            runtime_path="chat_agent",
            runtime_profile="default",
            primary_model="openrouter/anthropic/claude-sonnet-4",
            primary_api_base="https://openrouter.ai/api/v1",
            primary_api_key="primary-key",
            primary_profile="default",
            ordered_targets=[
                {
                    "model_id": "openai/gpt-4.1-nano",
                    "api_base": "https://api.openai.com/v1",
                    "api_key": "fallback-key",
                    "profile": "default",
                    "source": "fallback_chain",
                    "live_feedback": _feedback_snapshot(
                        model_id="openai/gpt-4.1-nano",
                        api_base="https://api.openai.com/v1",
                        api_key="fallback-key",
                    ),
                    "policy_assessment": {
                        "required_policy_intents": [],
                        "matched_required_intents": [],
                        "missing_required_intents": [],
                        "cost_tier": "medium",
                        "latency_tier": "medium",
                        "task_class": "analysis",
                        "budget_class": "standard",
                        "within_cost_guardrail": True,
                        "within_latency_guardrail": True,
                        "required_task_class": "analysis",
                        "matched_task_class": True,
                        "max_budget_class": "high",
                        "within_budget_guardrail": True,
                        "policy_compliant": True,
                    },
                    "priority_components": {
                        "policy_score": 1.0,
                        "capability_priority": (),
                        "capability_gap_count": 0,
                        "capability_gap_penalty": 0.0,
                        "budget_preference_score": 0.0,
                        "preference_score": 1.0,
                        "live_feedback_penalty": 0.0,
                        "health_penalty": 0.0,
                        "guardrail_penalty": 0.0,
                        "compliance_penalty": 0.0,
                        "planning_score": 1.0,
                    },
                },
                {
                    "model_id": "openai/gpt-4o-mini",
                    "api_base": "https://api.openai.com/v1",
                    "api_key": "standby-key",
                    "profile": "default",
                    "source": "fallback_chain",
                    "live_feedback": _feedback_snapshot(
                        model_id="openai/gpt-4o-mini",
                        api_base="https://api.openai.com/v1",
                        api_key="standby-key",
                    ),
                    "policy_assessment": {
                        "required_policy_intents": [],
                        "matched_required_intents": [],
                        "missing_required_intents": [],
                        "cost_tier": "medium",
                        "latency_tier": "medium",
                        "task_class": "analysis",
                        "budget_class": "standard",
                        "within_cost_guardrail": True,
                        "within_latency_guardrail": True,
                        "required_task_class": "analysis",
                        "matched_task_class": True,
                        "max_budget_class": "high",
                        "within_budget_guardrail": True,
                        "policy_compliant": True,
                    },
                    "priority_components": {
                        "policy_score": 3.0,
                        "capability_priority": (),
                        "capability_gap_count": 0,
                        "capability_gap_penalty": 0.0,
                        "budget_preference_score": 0.0,
                        "preference_score": 3.0,
                        "live_feedback_penalty": 0.0,
                        "health_penalty": 0.0,
                        "guardrail_penalty": 0.0,
                        "compliance_penalty": 0.0,
                        "planning_score": 3.0,
                    },
                },
            ],
            rerouted=True,
            rerouted_due_to_policy=False,
        )

    assert details["selection_policy_mode"] == "legacy_ordered_attemptable"
    assert details["planning_winner_model"] == "openai/gpt-4o-mini"
    assert details["planning_winner_selected"] is False
    assert details["route_comparison_summary"].startswith(
        "selected openai/gpt-4.1-nano by legacy ordering even though openai/gpt-4o-mini"
    )


def test_fallback_litellm_model_skips_duplicate_fallback_target():
    with (
        patch.object(settings, "fallback_model", "openai/gpt-4o-mini"),
        patch.object(settings, "fallback_llm_api_key", ""),
        patch.object(settings, "fallback_llm_api_base", "http://localhost:11434/v1"),
    ):
        model = FallbackLiteLLMModel(
            model_id="openai/gpt-4o-mini",
            api_key="primary-key",
            api_base="http://localhost:11434/v1",
            temperature=0.3,
            max_tokens=256,
        )

    assert model._fallback_model is None


def test_fallback_litellm_model_deduplicates_chain_targets():
    with (
        patch.object(settings, "fallback_model", "openai/gpt-4o-mini"),
        patch.object(
            settings,
            "fallback_models",
            "openai/gpt-4o-mini,openai/gpt-4o-mini,openai/gpt-4.1-mini",
        ),
        patch.object(settings, "fallback_llm_api_key", ""),
        patch.object(settings, "fallback_llm_api_base", ""),
    ):
        model = FallbackLiteLLMModel(
            model_id="openrouter/anthropic/claude-sonnet-4",
            api_key="primary-key",
            api_base="https://openrouter.ai/api/v1",
            temperature=0.3,
            max_tokens=256,
        )

    assert [candidate.model_id for candidate in model._fallback_models] == [
        "openai/gpt-4o-mini",
        "openai/gpt-4.1-mini",
    ]


# --- ADR-040: timeout and late-success coverage on the governed own-server seam ---
#
# The legacy LiteLLM transport is gone, so these drive the caller-side timeout
# bookkeeping (request deadline, ``_mark_request_timed_out``, ``llm_timed_out``)
# through a stand-in for ``_own_server_completion_sync``. The stand-in keeps the
# real adapter's success gate: it logs ``llm_primary_success`` only when
# ``_can_log_request`` still allows it, exactly as the adapter does.

_OWN_SERVER_CONTEXT = SimpleNamespace(allowed_provider_kinds=("own_server",))


def _own_server_success_after(release, returned, response):
    import src.llm_runtime as runtime
    from tests.support.sync import LIVENESS_SECONDS

    def _adapter(**kwargs):
        release.wait(LIVENESS_SECONDS)
        returned.set()
        if runtime._can_log_request(kwargs["request_id"]):
            runtime._log_llm_runtime_event_sync(
                event_type="llm_primary_success",
                summary="Own-server completion succeeded",
                details={"runtime_path": kwargs["runtime_path"], "provider": "own_server"},
                request_id=kwargs["request_id"],
            )
        return response

    return _adapter


def _watch_completion_worker():
    """A patch of the worker's entry point and the event set when the worker has finished."""
    import threading

    import src.llm_runtime as runtime

    finished = threading.Event()
    original = runtime.completion_with_fallback_sync

    def watched(**kwargs):
        try:
            return original(**kwargs)
        finally:
            finished.set()
    return patch.object(runtime, "completion_with_fallback_sync", side_effect=watched), finished


@pytest.mark.asyncio
# The worker thread writes its own audit rows while the caller's loop records
# the timeout; a file database gives each writer its own pooled connection.
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_completion_timeout_does_not_log_late_own_server_success(async_db):
    # The stand-in owns the success gate, so this does not cover the real adapter's gate.
    import asyncio
    import threading

    from src.audit.repository import audit_repository
    from src.llm_runtime import completion_with_fallback
    from tests.support.sync import LIVENESS_SECONDS

    release, returned = threading.Event(), threading.Event()
    watched_worker, worker_finished = _watch_completion_worker()
    with (
        patch("src.llm_runtime._own_server_completion_sync",
              side_effect=_own_server_success_after(release, returned, MagicMock())),
        watched_worker,
    ):
        with pytest.raises(asyncio.TimeoutError):
            await completion_with_fallback(
                messages=[{"role": "user", "content": "hello"}],
                temperature=0.3,
                max_tokens=256,
                timeout=0.5,  # the server answers only after it; the worker must start within it
                request_context=_OWN_SERVER_CONTEXT,
            )
        release.set()
        assert await asyncio.to_thread(worker_finished.wait, LIVENESS_SECONDS)
        assert returned.is_set()  # the server's success did arrive, late

    events = await audit_repository.list_events(limit=10)
    assert [e for e in events if e["event_type"] == "llm_primary_success"] == []
    timeout_events = [e for e in events if e["event_type"] == "llm_timed_out"]
    assert timeout_events
    assert timeout_events[0]["details"]["runtime_path"] == "completion"
    assert timeout_events[0]["details"]["timeout_seconds"] == 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_completion_timeout_ignores_late_own_server_success_when_the_loop_stalls(async_db):
    """A server returning after the caller's deadline is late even if the
    caller's loop has not yet marked the timeout (a stalled loop)."""
    # The stand-in owns the success gate, so this does not cover the real adapter's gate.
    import asyncio
    import threading

    import src.llm_runtime as runtime
    from src.audit.repository import audit_repository
    from tests.support.sync import LIVENESS_SECONDS

    release, returned = threading.Event(), threading.Event()
    watched_worker, worker_finished = _watch_completion_worker()
    original_mark = runtime._mark_request_timed_out

    def _stalled_mark(request_id):
        release.set()  # the loop is blocked here past the server's late return
        assert worker_finished.wait(LIVENESS_SECONDS)
        original_mark(request_id)

    with (
        patch("src.llm_runtime._own_server_completion_sync",
              side_effect=_own_server_success_after(release, returned, MagicMock())),
        watched_worker,
        patch.object(runtime, "_mark_request_timed_out", side_effect=_stalled_mark),
    ):
        with pytest.raises(asyncio.TimeoutError):
            await runtime.completion_with_fallback(
                messages=[{"role": "user", "content": "hello"}],
                temperature=0.3,
                max_tokens=256,
                timeout=0.5,
                request_context=_OWN_SERVER_CONTEXT,
            )
        assert await asyncio.to_thread(worker_finished.wait, LIVENESS_SECONDS)
        assert returned.is_set()

    events = await audit_repository.list_events(limit=10)
    assert [e for e in events if e["event_type"] == "llm_primary_success"] == []
    assert [e for e in events if e["event_type"] == "llm_timed_out"]


def test_agent_generate_skips_late_own_server_success_after_timeout(async_db):
    # The stand-in owns the success gate, so this does not cover the real adapter's gate.
    import asyncio
    import threading

    from src.audit.repository import audit_repository
    from src.llm_runtime import (
        _finish_request,
        _mark_request_timed_out,
        _register_request,
        reset_current_llm_request_id,
        set_current_llm_request_id,
    )

    release, returned = threading.Event(), threading.Event()
    release.set()
    response = MagicMock()
    request_id = "agent-timeout-1"
    _register_request(request_id)
    token = set_current_llm_request_id(request_id)
    try:
        _mark_request_timed_out(request_id)
        with (
            patch("src.llm_runtime._own_server_runtime_controls", return_value=None),
            patch("src.llm_runtime._own_server_completion_sync",
                  side_effect=_own_server_success_after(release, returned, response)) as adapter,
        ):
            model = FallbackLiteLLMModel(
                model_id="openai/model-v1",
                api_key="",
                api_base="http://127.0.0.1:8000/v1",
                temperature=0.3,
                max_tokens=256,
                runtime_path="chat_agent",
            )
            result = model.generate([{"role": "user", "content": "hello"}],
                request_context=_OWN_SERVER_CONTEXT)
    finally:
        reset_current_llm_request_id(token)
        _finish_request(request_id)

    assert result is response
    assert returned.is_set()
    assert adapter.call_args.kwargs["agent"] is True

    async def _fetch():
        events = await audit_repository.list_events(limit=10)
        return [e for e in events if e["event_type"] == "llm_primary_success"]

    assert asyncio.run(_fetch()) == []


def test_safe_error_redacts_fallback_key():
    from src.llm_runtime import _safe_error

    with patch.object(settings, "fallback_llm_api_key", "fallback-secret-key"):
        error = _safe_error("failed with fallback-secret-key then fallback-secret-key")

    assert "fallback-secret-key" not in error
    assert error.count("[redacted]") == 2


@pytest.mark.parametrize("kind", ["own_server", "near_tee"])
def test_governed_slot_contexts_never_consult_legacy_target_ordering(kind):
    """ADR-040 decision record: the multi-target ordering (guardrails, reroute,
    health, live feedback, routing log) never runs for a NEAR TEE or own-server
    context; those adapters return before any target is built or ordered."""
    adapter = "_own_server_completion_sync" if kind == "own_server" else "_near_tee_completion_sync"
    response = MagicMock()
    with (
        patch(f"src.llm_runtime.{adapter}", return_value=response) as governed,
        patch("src.llm_runtime._ordered_candidate_targets", side_effect=AssertionError("ordered")),
        patch("src.llm_runtime._fallback_targets", side_effect=AssertionError("fallback")),
        patch("src.llm_runtime._governed_preflight_target", side_effect=AssertionError("preflight")),
    ):
        result = completion_with_fallback_sync(
            messages=[{"role": "user", "content": "hello"}],
            temperature=0.2,
            max_tokens=64,
            request_context=SimpleNamespace(allowed_provider_kinds=(kind,)),
        )

    assert result is response
    governed.assert_called_once()


def test_leftover_local_first_intent_adds_no_capability_gap():
    """ADR-040: an old "local_first" intent is ignored, not scored as a missing capability."""
    from src.llm_runtime import _capability_gap_penalty, _capability_priority, _desired_capabilities

    with patch("src.llm_runtime.provider_capabilities", return_value=("reasoning",)):
        with_leftover = _capability_priority(model_id="m", profile=None,
            desired_capabilities=_desired_capabilities(["local_first", "reasoning"]))
        without = _capability_priority(model_id="m", profile=None,
            desired_capabilities=_desired_capabilities(["reasoning"]))

    assert _desired_capabilities(["local_first", "reasoning", "tool_use"]) == ["reasoning", "tool_use"]
    assert with_leftover == without == (0,)
    assert _capability_gap_penalty(with_leftover) == 0.0

"""OpenRouter-only active model-fabric policy tests."""

from dataclasses import replace
import time

import pytest

# ADR-035 retired OpenRouter by policy. This module pins the historical
# structural OpenRouter contract (still used to validate retained, readable
# configuration) behind the explicit legacy fixture. Retirement-blocked
# behavior is asserted in tests/test_openrouter_retirement.py.

from unittest.mock import AsyncMock, patch
from config.settings import settings
from src.model_fabric import (
    ACTIVE_PROVIDER_KINDS,
    EndpointClass,
    InferenceRequestContext,
    InferenceRequirements,
    InferenceWorkload,
    OPENROUTER_API_BASE,
    ProviderProfile,
    active_provider_exclusion_reason,
    candidate_from_profile,
    profile_exclusion_reason,
    select_route,
)
from src.model_fabric.caller_context import build_canonical_inference_context
from src.model_fabric.configuration import (
    CONFIG_SCHEMA_VERSION,
    ModelFabricConfiguration,
    WorkloadPolicy,
    _configuration_from_payload,
    validate_active_model_fabric_configuration,
)
from src.model_fabric.proofs import build_model_route_proof
from src.llm_runtime import effective_runtime_model_id
from src.model_fabric.contracts import NoCompliantModelRouteError
from src.security.trust_contract import (
    AuthorityGrant,
    ContentOrigin,
    EgressClass,
    PrincipalType,
    TrustPrincipal,
    TrustProvenance,
    canonical_digest,
)

def _profile(**changes) -> ProviderProfile:
    values = {
        "id": "openrouter-test",
        "provider_kind": "openrouter",
        "model": "anthropic/claude-sonnet-4",
        "api_base": OPENROUTER_API_BASE,
        "secret_env": "OPENROUTER_API_KEY",
        "options": {
            "provider": {
                "only": ["anthropic"],
                "allow_fallbacks": False,
                "require_parameters": True,
                "data_collection": "deny",
            }
        },
        "capabilities": ("text",),
        "task_class": "chat",
        "task_classes": ("chat",),
        "enabled": True,
        "keyless": False,
        "transport_adapter": "openai_compatible_chat",
        "context_window_tokens": 8192,
        "max_output_tokens": 1024,
        "cost_microusd": 500,
        "cost_source": "test-pricing",
        "cost_source_updated_at": 100.0,
        "max_latency_ms": 5000,
    }
    values.update(changes)
    return ProviderProfile(**values)

def _context(*, fallback_allowed: bool = False) -> InferenceRequestContext:
    principal = TrustPrincipal(
        principal_id="operator-policy-test",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        session_id="session-policy-test",
    )
    digest = canonical_digest({"message": "hello"})
    return InferenceRequestContext(
        principal=principal,
        session_id=principal.session_id,
        job_id="",
        provenance=(
            TrustProvenance(
                origin=ContentOrigin.OPERATOR_INPUT,
                source_id="policy-test",
                data_digest=digest,
                egress_class=EgressClass.CLOUD_ALLOWED_FULL,
                instruction_authority=True,
            ),
        ),
        data_digest=digest,
        egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        transformation_digest=canonical_digest({"redaction": "none"}),
        request_id="request-policy-test",
        runtime_path="chat_agent",
        workload=InferenceWorkload.INTERACTIVE,
        requirements=InferenceRequirements(
            capabilities=("text",),
            context_tokens=4096,
            output_tokens=512,
            max_cost_microusd=1000,
            max_local_resource_ms=None,
            max_latency_ms=10000,
            task_class="chat",
        ),
        deadline_at=200.0,
        fallback_allowed=fallback_allowed,
        redaction_applied=False,
    )

def _proofs(profile: ProviderProfile) -> tuple:
    candidate = candidate_from_profile(profile)
    now = 100.0
    values = {
        "text": "supported",
        "context_tokens": 8192,
        "output_tokens": 1024,
        "latency_ms": 5000,
        "task_class": "chat",
        "health": "healthy",
        "cost_microusd": 500,
    }
    return tuple(
        build_model_route_proof(
            profile=profile,
            endpoint_class=candidate.endpoint_class,
            adapter=candidate.adapter,
            capability=capability,
            canary_version="policy-test-v1",
            outcome="passed",
            checked_at=now - 1,
            expires_at=now + 100,
            probe_receipt_id=f"probe-{capability}",
            probe_receipt_hash="a" * 64,
            proven_value=value,
        )
        for capability, value in values.items()
    )

def test_active_provider_policy_is_openrouter_only_but_legacy_families_remain_known():
    assert ACTIVE_PROVIDER_KINDS == frozenset({"openrouter"})
    for provider_kind in ("openai", "openai_compatible"):
        profile = _profile(provider_kind=provider_kind)
        assert active_provider_exclusion_reason(profile) == "provider_kind_not_allowed"
        assert profile_exclusion_reason(profile) == "provider_kind_not_allowed"
    # ADR-040: the local/ollama kinds are retired, not merely inactive.
    for provider_kind in ("local", "ollama"):
        profile = _profile(provider_kind=provider_kind)
        assert active_provider_exclusion_reason(profile) == "provider_family_excluded"
        assert profile_exclusion_reason(profile) == "provider_family_excluded"

def test_openrouter_phase_rejects_unregistered_sync_route_before_litellm(monkeypatch):
    from src.llm_runtime import completion_with_fallback_sync

    monkeypatch.setattr(settings, "openrouter_provider_only", True)
    with patch("litellm.completion") as transport:
        with pytest.raises(NoCompliantModelRouteError) as refused:
            completion_with_fallback_sync(
                messages=[{"role": "user", "content": "should not dispatch"}],
                temperature=0.0,
                max_tokens=32,
                runtime_path="unregistered_route",
            )
    transport.assert_not_called()
    assert refused.value.reason_codes == ("no_governed_route",)

def test_historical_provider_agnostic_configuration_can_be_read_but_cannot_be_activated():
    legacy = {
        "id": "historical-local",
        "provider_kind": "local",
        "model": "gemma",
        "api_base": "http://127.0.0.1:8000/v1",
        "capabilities": ["text"],
        "keyless": True,
        "transport_adapter": "openai_compatible_chat",
    }
    configuration = _configuration_from_payload(
        {
            "schema_version": CONFIG_SCHEMA_VERSION,
            "profiles": [legacy],
            "workload_policies": [],
        }
    )
    assert configuration.status == "ready"
    assert configuration.profiles[0].provider_kind == "local"
    with pytest.raises(ValueError, match="provider_family_excluded"):
        validate_active_model_fabric_configuration(configuration)

def test_active_configuration_rejects_fallback_policy_and_non_openrouter_allowlist():
    profile = _profile()
    with pytest.raises(ValueError, match="disable fallback"):
        validate_active_model_fabric_configuration(
            ModelFabricConfiguration(
                profiles=(profile,),
                workload_policies=(WorkloadPolicy("chat_agent", fallback_allowed=True),),
                status="ready",
            )
        )
    with pytest.raises(ValueError, match="may allow only openrouter"):
        validate_active_model_fabric_configuration(
            ModelFabricConfiguration(
                profiles=(profile,),
                workload_policies=(
                    WorkloadPolicy("chat_agent", allowed_provider_kinds=("local",)),
                ),
                status="ready",
            )
        )

def test_canonical_runtime_ignores_persisted_model_override(monkeypatch):
    # The invariant is ignoring the override, independent of an operator's env.
    monkeypatch.setattr(settings, "default_model", "openrouter/anthropic/claude-sonnet-4")
    with patch.object(
        settings,
        "runtime_model_overrides",
        "chat_agent=default:openai/gpt-4.1-mini",
    ):
        model_id = effective_runtime_model_id(runtime_path="chat_agent")

    assert model_id == "openrouter/anthropic/claude-sonnet-4"

def test_builtin_embedding_profile_is_derived_only_from_explicit_openrouter_model(monkeypatch):
    from src.llm_runtime import _builtin_provider_profiles

    monkeypatch.setattr(settings, "embedding_model", "")
    assert "memory_embedding" not in _builtin_provider_profiles()

    monkeypatch.setattr(
        settings,
        "embedding_model",
        "openrouter/openai/text-embedding-3-small",
    )
    monkeypatch.setattr(settings, "openrouter_allowed_upstreams", "openai")
    profile = _builtin_provider_profiles()["memory_embedding"]
    assert profile.model == "openai/text-embedding-3-small"
    assert profile.routing_model == "openrouter/openai/text-embedding-3-small"
    assert profile.transport_adapter == "openai_compatible_embeddings"
    assert profile.capabilities == ("embedding",)
    assert profile.options["provider"]["only"] == ["openai"]

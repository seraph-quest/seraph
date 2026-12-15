from pathlib import Path
import time
from unittest.mock import AsyncMock, patch

import pytest

from config.settings import settings
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.llm_runtime import provider_profiles
from src.model_fabric.caller_context import build_canonical_inference_context
from src.model_fabric.contracts import OPENROUTER_API_BASE, ProviderProfile
from src.model_fabric.configuration import (
    CONFIG_SCHEMA_VERSION,
    _configuration_from_payload,
    read_model_fabric_configuration,
)
from src.model_fabric.probe import CapabilityProbeObservation
from src.model_fabric.receipts import ReceiptPersistenceResult
from src.security.trust_contract import (
    AuthorityGrant,
    EgressClass,
    PrincipalType,
    TrustPrincipal,
    canonical_digest,
)

# ADR-035 retired OpenRouter by policy: the settings API now refuses OpenRouter
# profile saves and canaries (tests/test_openrouter_retirement.py). This module
# pins the historical generic-profile/canary mechanics behind the explicit

PERSISTED_PROFILE_ID = "persisted-openrouter"
PERSISTED_MODEL = "anthropic/claude-sonnet-4"
_OPENROUTER_OPTIONS = {
    "provider": {
        "only": ["anthropic"],
        "allow_fallbacks": False,
        "require_parameters": True,
        "data_collection": "deny",
        "zdr": True,
    }
}

def _redacted_near_tee_route_policy(runtime_path: str):
    """A NEAR TEE text-slot policy widened to redacted cloud egress (#1484).

    The retired OpenRouter vehicle is gone, so this settings-API redaction
    guard pins a near_tee_route policy directly: the retirement gate in
    build_canonical_inference_context passes and the redaction binding below
    it is what runs. Values mirror near_tee_policy_for_runtime (ADR-035).
    """
    from src.model_fabric.configuration import WorkloadPolicy
    return WorkloadPolicy(
        runtime_path,
        egress_class=EgressClass.CLOUD_ALLOWED_REDACTED,
        cloud_egress_acknowledged=True,
        allowed_provider_kinds=("near_tee",),
    )

def _profile_payload(*, profile_id=PERSISTED_PROFILE_ID):
    return {
        "id": profile_id,
        "provider_kind": "openrouter",
        "model": PERSISTED_MODEL,
        "api_base": OPENROUTER_API_BASE,
        "secret_env": "OPENROUTER_API_KEY",
        "options": _OPENROUTER_OPTIONS,
        "capabilities": ["text", "structured_output"],
        "enabled": True,
        "keyless": False,
        "transport_adapter": "openai_compatible_chat",
        "context_window_tokens": 8192,
        "max_output_tokens": 1024,
        "max_latency_ms": 2000,
        "cost_microusd": 500,
        "cost_source": "test-pricing",
        "cost_source_updated_at": time.time() - 10,
        "task_class": "interactive_chat",
        "task_classes": ["interactive_chat"],
    }

def _remote_profile_payload(*, cost_source: str = "provider_pricing_v1"):
    profile = _profile_payload(profile_id="persisted-remote")
    profile.update(
        {
            "api_base": "https://models.example/v1",
            "cost_microusd": 250,
            "cost_source": cost_source,
            "cost_source_updated_at": time.time() - 10,
        }
    )
    return profile

@pytest.fixture
def model_fabric_workspace(tmp_path, monkeypatch):
    from src.model_fabric.runtime_status import clear_receipt_persistence_observations

    clear_receipt_persistence_observations()
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(tmp_path.parent / f"{tmp_path.name}-lifecycle"))
    from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory
    prepare_lifecycle_directory(ProductionWorkspace(host_root=tmp_path))
    monkeypatch.setattr(settings, "openrouter_provider_only", True)
    monkeypatch.setattr(settings, "openrouter_api_key", "test-openrouter-key")
    monkeypatch.setattr(settings, "openrouter_allowed_upstreams", "anthropic")
    monkeypatch.setattr(settings, "openrouter_allow_fallbacks", False)
    monkeypatch.setattr(settings, "openrouter_require_parameters", True)
    monkeypatch.setattr(settings, "openrouter_data_collection", "deny")
    monkeypatch.setattr(settings, "openrouter_zero_data_retention", True)
    monkeypatch.setattr(settings, "screen_analysis_model", "")
    principal = TrustPrincipal(
        principal_id="operator-test",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        session_id="session-test",
    )
    tokens = set_runtime_context("session-test", "high_risk", trust_principal=principal)
    try:
        yield tmp_path
    finally:
        reset_runtime_context(tokens)

@pytest.mark.asyncio
async def test_retired_audio_metadata_selection_is_refused(client, model_fabric_workspace):
    """#1179: the audio documentation metadata selection was retired with voice input."""
    before = read_model_fabric_configuration()
    response = await client.put(
        "/api/settings/model-fabric",
        json={"audio_metadata_access": {"action": "disable"}, "expected_policy_revision": 1},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "audio_route_retired"
    assert read_model_fabric_configuration() == before

@pytest.mark.asyncio
async def test_cloud_widening_without_acknowledgement_is_rejected(client, model_fabric_workspace):
    response = await client.put(
        "/api/settings/model-fabric",
        json={
            "workload_policies": [
                {"runtime_path": "chat_agent", "egress_class": "cloud_allowed_full"}
            ]
        },
    )
    assert response.status_code == 422
    assert "explicit operator acknowledgement" in response.json()["detail"]
    assert read_model_fabric_configuration().status == "missing"

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cost_source",
    ("provider pricing", "https://models.example/pricing", "x" * 129),
)
async def test_cost_source_rejects_values_receipts_cannot_safely_persist(
    client,
    model_fabric_workspace,
    cost_source,
):
    response = await client.put(
        "/api/settings/model-fabric",
        json={"profiles": [_remote_profile_payload(cost_source=cost_source)]},
    )
    assert response.status_code == 422
    assert read_model_fabric_configuration().status == "missing"

def test_configuration_rejects_unsafe_cost_source_without_api_validation():
    with pytest.raises(ValueError, match="cost source must be a bounded safe identifier"):
        _configuration_from_payload(
            {
                "schema_version": CONFIG_SCHEMA_VERSION,
                "profiles": [_remote_profile_payload(cost_source="provider pricing")],
                "workload_policies": [],
            }
        )

@pytest.mark.asyncio
async def test_cloud_widening_binds_redaction_evidence_without_cost_ceiling(
    client,
    model_fabric_workspace,
    monkeypatch,
):
    # #1284: cloud widening no longer requires a cost ceiling.
    configured = await client.put(
        "/api/settings/model-fabric",
        json={
            "workload_policies": [
                {
                    "runtime_path": "chat_agent",
                    "egress_class": "cloud_allowed_redacted",
                    "cloud_egress_acknowledged": True,
                }
            ]
        },
    )
    assert configured.status_code == 200, configured.text
    # #1484: the retired OpenRouter vehicle is gone; pin a NEAR TEE text-slot
    # policy so the retirement gate passes and the redaction binding runs.
    monkeypatch.setattr(
        "src.model_fabric.caller_context.effective_workload_policy",
        _redacted_near_tee_route_policy,
    )
    principal = TrustPrincipal(
        principal_id="operator-test",
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        session_id="session-test",
    )
    transformation = canonical_digest({"redaction": "fixture-v1"})
    context = build_canonical_inference_context(
        "chat_agent",
        payload={"message": "redacted"},
        output_tokens=64,
        timeout_seconds=5,
        principal=principal,
        session_id="session-test",
        transformation_digest=transformation,
        redaction_applied=True,
    )
    assert context.egress_class is EgressClass.CLOUD_ALLOWED_REDACTED
    assert context.requirements.max_cost_microusd is None
    assert context.transformation_digest == transformation
    assert context.redaction_applied is True

@pytest.mark.parametrize("capability", ["tool_use", "vision"])
def test_chat_canary_digest_payload_is_exact_transport_json_for_tool_and_vision(capability):
    from src.api.model_fabric_settings import _canary_fixture
    from src.model_fabric import ProviderProfile

    profile = ProviderProfile(**_profile_payload(profile_id="chat-test"))
    fixture = _canary_fixture(profile, capability)

    assert fixture["digest_payload"] is fixture["json"]
    assert canonical_digest(fixture["digest_payload"]) == canonical_digest(fixture["json"])
    assert "canary_version" not in fixture["digest_payload"]
    assert "transport" not in fixture["digest_payload"]
    assert fixture["json"]["model"] == PERSISTED_MODEL
    if capability == "tool_use":
        assert fixture["json"]["tools"]
        assert fixture["json"]["tool_choice"]
    else:
        content = fixture["json"]["messages"][0]["content"]
        assert content[1]["type"] == "image_url"

def test_openrouter_vision_canary_digest_payload_is_exact_transport_json():
    from src.api.model_fabric_settings import _canary_fixture
    from src.model_fabric import ProviderProfile

    payload = _profile_payload(profile_id="openrouter-screenshot-vision")
    payload.update(
        {
            "capabilities": ["text", "vision", "structured_output"],
            "task_class": "vision_analysis",
            "task_classes": ["vision_analysis"],
        }
    )
    profile = ProviderProfile(**payload)
    fixture = _canary_fixture(profile, "vision")

    assert fixture["digest_payload"] is fixture["json"]
    assert canonical_digest(fixture["digest_payload"]) == canonical_digest(fixture["json"])
    assert fixture["json"]["model"] == PERSISTED_MODEL
    content = fixture["json"]["messages"][0]["content"]
    assert content[1]["type"] == "image_url"
    assert "canary_version" not in fixture["digest_payload"]
    assert "transport" not in fixture["digest_payload"]

@pytest.mark.asyncio
async def test_static_guardrails_are_not_exposed_as_fake_canaries(
    client,
    model_fabric_workspace,
):
    # #1484: the OpenRouter profile setup is retired. The capability guard runs
    # before any profile lookup, so a static-guardrail capability is refused as
    # unsupported and never surfaced as a fake canary.
    response = await client.post(
        "/api/settings/model-fabric/canary",
        json={"profile_id": PERSISTED_PROFILE_ID, "capability": "context_tokens"},
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "Unsupported model capability"

@pytest.mark.asyncio
async def test_unauthenticated_canary_is_zero_transport(client, model_fabric_workspace, monkeypatch):
    # #1484: the OpenRouter profile setup is retired. The auth guard runs before
    # any profile lookup, so an unauthenticated canary is refused with zero
    # transport.
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-canary-password")
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    client.headers["origin"] = "http://localhost:3001"
    transport = AsyncMock(return_value=CapabilityProbeObservation(True, proven_value="verified"))
    tokens = set_runtime_context("", "high_risk", trust_principal=None)
    try:
        with patch("src.api.model_fabric_settings._execute_canary_transport", transport):
            response = await client.post(
                "/api/settings/model-fabric/canary",
                json={"profile_id": PERSISTED_PROFILE_ID, "capability": "text"},
            )
    finally:
        reset_runtime_context(tokens)
    assert response.status_code == 401
    assert transport.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_manual_canary_is_process_serialized(
    client, model_fabric_workspace, monkeypatch,
):
    # #1484: the OpenRouter canary vehicle is retired. The manual-canary lock guard
    # runs on an operator own-server text slot (ADR-040), a first-class routable
    # canary slot, so the process-serialization check keeps its teeth.
    from src.api.model_fabric_settings import _MANUAL_CANARY_LOCK
    from src.auth.service import authenticate_session
    from tests.test_own_server_text_slot import OwnServer, _configure, _login
    server = OwnServer().install(monkeypatch)
    owner = await _login(client, monkeypatch)
    await _configure(client, server)
    operator = await authenticate_session(owner["session_id"], touch=False)
    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    try:
        assert _MANUAL_CANARY_LOCK.acquire(blocking=False)
        try:
            response = await client.post(
                "/api/settings/model-fabric/canary",
                json={"profile_id": "own_server.text", "capability": "text",
                      "timeout_seconds": 30, "proof_ttl_seconds": 120},
            )
        finally:
            _MANUAL_CANARY_LOCK.release()
        assert response.status_code == 409
        assert "already running" in response.json()["detail"]
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_receipt_persistence_degradation_remains_operator_visible(
    client, model_fabric_workspace, monkeypatch,
):
    # #1484: the OpenRouter canary vehicle is retired. This persistence-degradation
    # guard runs on an operator own-server text slot (ADR-040), a first-class
    # routable canary slot, so the degraded-receipt path keeps its teeth.
    from src.auth.service import authenticate_session
    from tests.test_own_server_text_slot import OwnServer, _configure, _login
    server = OwnServer().install(monkeypatch)
    owner = await _login(client, monkeypatch)
    await _configure(client, server)
    operator = await authenticate_session(owner["session_id"], touch=False)
    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    try:
        degraded = ReceiptPersistenceResult.degraded("probe-test")
        with patch(
            "src.model_fabric.repository.model_fabric_repository.persist_route_receipt",
            AsyncMock(return_value=degraded),
        ):
            response = await client.post(
                "/api/settings/model-fabric/canary",
                json={"profile_id": "own_server.text", "capability": "text",
                      "timeout_seconds": 30, "proof_ttl_seconds": 120},
            )
        assert response.status_code == 200, response.text
        assert response.json()["receipt_persistence"] == "degraded"
        assert response.json()["proof"] is None

        runtime = await client.get("/api/runtime/status")
        assert runtime.json()["model_fabric"]["status"] == "degraded"
        workload = runtime.json()["model_fabric"]["workloads"]["capability_probe"]
        assert workload["persistence"] == "degraded"
        assert workload["persistence_error_code"] == "receipt_persistence_failed"
        assert workload["receipt_persistence_degraded"] is True
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_failed_canary_is_visible_as_failed_but_never_routable(
    client, model_fabric_workspace, monkeypatch,
):
    # #1484: the OpenRouter canary vehicle is retired. This failed-proof
    # visibility guard runs on an operator own-server text slot (ADR-040), a
    # first-class routable canary slot, so the failed-canary path keeps its teeth:
    # a failed proof is visible as failed but the profile is never routable.
    from src.auth.service import authenticate_session
    from tests.test_own_server_text_slot import OwnServer, _configure, _login
    server = OwnServer().install(monkeypatch)
    owner = await _login(client, monkeypatch)
    await _configure(client, server)
    server.mode = "error"  # OwnServer failing mode: the pinned server answers 500
    operator = await authenticate_session(owner["session_id"], touch=False)
    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    try:
        canary = await client.post(
            "/api/settings/model-fabric/canary",
            json={"profile_id": "own_server.text", "capability": "text",
                  "timeout_seconds": 30, "proof_ttl_seconds": 120},
        )
        assert canary.status_code == 200, canary.text
        assert canary.json()["outcome"] == "failed"
        assert canary.json()["proof"] is None

        response = await client.get("/api/settings/model-fabric")
        profile = next(item for item in response.json()["profiles"] if item["id"] == "own_server.text")
        assert profile["routable"] is False
        assert "proof_failed:text" in profile["non_routable_reasons"]

        runtime = await client.get("/api/runtime/status")
        proof_status = next(
            item for item in runtime.json()["model_fabric"]["proofs"]
            if item["profile_id"] == "own_server.text" and item["capability"] == "text"
        )
        assert proof_status["status"] == "failed"
        assert proof_status["outcome"] == "failed"
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_arbitrary_environment_credential_reference_is_rejected_and_not_echoed(
    client,
    model_fabric_workspace,
    monkeypatch,
):
    monkeypatch.setenv("SERAPH_EXFIL_TEST", "top-secret-value")
    profile = _profile_payload()
    # #1484: the OpenRouter vehicle is retired. The credential-reference guard
    # is provider-independent, so it runs on a non-OpenRouter supported kind.
    profile.update({"provider_kind": "openai_compatible", "keyless": False,
                    "secret_env": "SERAPH_EXFIL_TEST"})
    response = await client.put("/api/settings/model-fabric", json={"profiles": [profile]})
    assert response.status_code == 422
    serialized = response.text
    assert "SERAPH_EXFIL_TEST" not in serialized
    assert "top-secret-value" not in serialized

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_base", "adapter"),
    [
        ("http://user:pass@127.0.0.1:8000/v1", "openai_compatible_chat"),
        ("http://127.0.0.1:8000/v1?token=secret", "openai_compatible_chat"),
        ("http://127.0.0.1:8000/v1#fragment", "openai_compatible_chat"),
        ("not-a-url", "openai_compatible_chat"),
        ("http://127.0.0.1:8000/v1", "arbitrary_adapter"),
    ],
)
async def test_unsafe_endpoint_or_adapter_is_rejected(
    client,
    model_fabric_workspace,
    api_base,
    adapter,
):
    profile = _profile_payload()
    # #1484: the OpenRouter vehicle is retired. The endpoint/adapter guard is
    # provider-independent, so it runs on a non-OpenRouter supported kind.
    profile.update({"provider_kind": "openai_compatible", "api_base": api_base,
                    "transport_adapter": adapter})
    response = await client.put("/api/settings/model-fabric", json={"profiles": [profile]})
    assert response.status_code == 422
    assert "pass" not in response.text
    assert "token=secret" not in response.text

@pytest.mark.asyncio
async def test_invalid_persisted_metadata_is_operator_visible(client, model_fabric_workspace):
    path = Path(settings.workspace_dir) / "model-fabric-settings.json"
    path.write_text("{invalid", encoding="utf-8")

    response = await client.get("/api/settings/model-fabric")
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["error_code"] == "configuration_unreadable"

    runtime = await client.get("/api/runtime/status")
    assert runtime.json()["model_fabric"]["status"] == "degraded"

@pytest.mark.asyncio
async def test_transitional_provider_is_visible_only_as_excluded(client, model_fabric_workspace):
    response = await client.get("/api/settings/model-fabric")
    assert response.status_code == 200
    payload = response.json()
    assert all(profile["provider_kind"] != "anthropic" for profile in payload["profiles"])
    claude = next(
        profile for profile in payload["excluded_profiles"]
        if profile["provider_kind"] == "anthropic"
    )
    assert claude["model_fabric_eligible"] is False
    assert claude["model_fabric_exclusion_reason"] == "provider_family_excluded"
    assert "secret_env" not in claude

def test_streaming_canary_rejects_keepalives_and_requires_content_delta():
    from src.api.model_fabric_settings import _streaming_canary_delta

    assert _streaming_canary_delta(": keepalive") is False
    assert _streaming_canary_delta("data: [DONE]") is False
    assert _streaming_canary_delta('data: {"choices":[{"delta":{"role":"assistant"}}]}') is False
    assert _streaming_canary_delta('data: {"choices":[{"delta":{"content":"OK"}}]}') is True

def test_legacy_advisory_profile_tags_remain_excluded_without_fake_proof_requirements():
    from src.api.model_fabric_settings import _operator_profile_statuses

    profile = ProviderProfile(
        id="local-advisory",
        provider_kind="openai_compatible",
        model="gemma",
        api_base="http://127.0.0.1:8000/v1",
        capabilities=("text", "local", "private", "reasoning_profile", "coding"),
        keyless=True,
        transport_adapter="openai_compatible_chat",
        context_window_tokens=8192,
        max_output_tokens=1024,
        local_resource_ms=2000,
        max_latency_ms=2000,
        task_classes=("interactive_chat",),
    )
    proofs = [
        {"profile_id": profile.id, "capability": capability, "status": "fresh"}
        for capability in ("text", "health", "latency_ms")
    ]
    with patch("src.api.model_fabric_settings.provider_profiles", return_value={profile.id: profile}):
        status = _operator_profile_statuses(proofs)[0]

    assert status["routable"] is False
    assert status["model_fabric_eligible"] is False
    assert status["model_fabric_exclusion_reason"] == "provider_kind_not_allowed"
    assert status["capabilities"] == ["text", "local", "private", "reasoning_profile", "coding"]
    assert status["non_routable_reasons"] == ["provider_kind_not_allowed"]
    assert not any("local" in reason or "coding" in reason for reason in status["non_routable_reasons"])

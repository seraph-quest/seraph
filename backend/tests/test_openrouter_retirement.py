"""ADR-035 PR3a: OpenRouter retired by policy, provider-neutral lane config.

Every provider transport is intercepted with spies that fail the test if they
are called. No provider, network or inference call is made.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, replace
import json
from unittest.mock import patch

import httpx
import pytest

from config.settings import settings
from src.model_fabric import retirement
from src.model_fabric.caller_context import CANONICAL_ROUTE_SPECS, build_canonical_inference_context
from src.model_fabric.configuration import (
    InferenceLaneConfig,
    OpenRouterSetup,
    ModelFabricConfiguration,
    _configuration_from_payload,
    _configuration_payload,
    effective_inference_lane,
    effective_provider_profiles,
    effective_workload_policy,
    migrate_inference_lane,
    read_model_fabric_configuration,
    retire_openrouter_setup,
)
from src.model_fabric.contracts import NoCompliantModelRouteError
from src.model_fabric.retirement import OPENROUTER_RETIRED_REASON, ProviderRetiredError
from src.security.trust_contract import AuthorityGrant, EgressClass, PrincipalType, TrustPrincipal
from tests.test_model_fabric_openrouter_policy import _context, _profile, _proofs
from tests.test_openrouter_setup_api import _v2_setup_payload, keyless_openrouter, model_fabric_workspace  # noqa: F401


def _principal() -> TrustPrincipal:
    return TrustPrincipal(principal_id="operator-retirement", principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,), session_id="session-retirement")


@contextmanager
def _no_provider_contact():
    """Intercept every provider transport; any call fails the test."""
    calls: list[str] = []

    def forbidden(name, original=None):
        def spy(self=None, *args, **kwargs):
            # The in-process ASGI test client is not a provider transport.
            if original is not None and isinstance(getattr(self, "_transport", None), httpx.ASGITransport):
                return original(self, *args, **kwargs)
            calls.append(name)
            raise AssertionError(f"provider transport contacted: {name}")
        return spy

    with (
        patch.object(httpx.Client, "post", forbidden("httpx.Client.post")),
        patch.object(httpx.Client, "stream", forbidden("httpx.Client.stream")),
        patch.object(httpx.AsyncClient, "post", forbidden("httpx.AsyncClient.post", httpx.AsyncClient.post)),
        patch.object(httpx.AsyncClient, "stream", forbidden("httpx.AsyncClient.stream", httpx.AsyncClient.stream)),
        patch("litellm.completion", forbidden("litellm.completion")),
        patch("litellm.acompletion", forbidden("litellm.acompletion")),
    ):
        yield calls
    assert calls == []


def _legacy_context(runtime_path="chat_agent", **kwargs):
    """Build a context the way a pre-retirement caller (or a stale one) would."""
    with patch.object(retirement, "_OPENROUTER_RETIRED", False):
        return build_canonical_inference_context(runtime_path, payload={"message": "hello"},
            output_tokens=64, timeout_seconds=5, principal=_principal(),
            session_id="session-retirement", **kwargs)


# ── Policy surface ───────────────────────────────────────────────


def test_retirement_is_policy_not_configuration(monkeypatch):
    monkeypatch.setenv("SERAPH_OPENROUTER_RETIRED", "false")
    monkeypatch.setattr(settings, "openrouter_provider_only", False)
    assert retirement.openrouter_retired() is True
    assert retirement.provider_retirement_reason("openrouter") == OPENROUTER_RETIRED_REASON
    assert retirement.provider_retirement_reason("near") is None


def test_selector_denies_openrouter_with_stable_reason_and_no_fallback():
    from src.model_fabric import active_provider_exclusion_reason, candidate_from_profile, select_route
    profile = _profile()
    assert active_provider_exclusion_reason(profile) == OPENROUTER_RETIRED_REASON
    decision = select_route(_context(fallback_allowed=True), (candidate_from_profile(profile),
        candidate_from_profile(_profile(id="openrouter-fallback"), source="fallback")), _proofs(profile), now=100.0)
    assert decision.allowed is False
    assert {item.reason_code for item in decision.rejections} == {OPENROUTER_RETIRED_REASON}


@pytest.mark.parametrize("runtime_path", sorted([*CANONICAL_ROUTE_SPECS, "mcp_fixture"]))
def test_every_canonical_route_fails_closed_before_context(runtime_path):
    principal = _principal()
    if runtime_path == "audio_transcription":
        principal = replace(principal, grants=(*principal.grants, AuthorityGrant.INGRESS))
    with pytest.raises(NoCompliantModelRouteError) as raised:
        build_canonical_inference_context(runtime_path, payload={"message": "hello"}, output_tokens=64,
            timeout_seconds=5, principal=principal, session_id=principal.session_id)
    assert raised.value.reason_codes == (OPENROUTER_RETIRED_REASON,)
    assert str(raised.value) == OPENROUTER_RETIRED_REASON
    assert isinstance(raised.value.__cause__, ProviderRetiredError)
    # Retirement is checked before identity: an unauthenticated caller gets the same reason.
    with pytest.raises(NoCompliantModelRouteError):
        build_canonical_inference_context(runtime_path, payload={}, output_tokens=1, timeout_seconds=1)


def test_effective_policy_has_no_active_provider_even_with_stored_openrouter(model_fabric_workspace):
    from src.model_fabric.configuration import write_model_fabric_configuration
    setup = OpenRouterSetup(model_ids=("openai/gpt-4o-mini",), capabilities=("text",),
        allowed_upstreams=("openai",), egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        cloud_egress_acknowledged=True, spend_ceiling_microusd=1000, request_cost_bound_microusd=100,
        credential_ref="env:OPENROUTER_API_KEY")
    write_model_fabric_configuration(ModelFabricConfiguration(status="ready", openrouter_setup=setup))
    for runtime_path in ("chat_agent", "screenshot_image_analysis", "memory_embedding", "daily_briefing"):
        policy = effective_workload_policy(runtime_path)
        assert policy.allowed_provider_kinds == () and policy.max_cost_microusd is None
        assert policy.egress_class is EgressClass.LOCAL_ONLY


# ── Zero contact on representative routes ────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_path", ["chat_agent", "daily_briefing", "end_of_day_goal_report",
    "cordis_interactive_inference", "cordis_background_inference"])
async def test_completion_with_fallback_never_contacts_openrouter(async_db, runtime_path):
    from src.llm_runtime import completion_with_fallback
    context = _legacy_context(runtime_path)
    with _no_provider_contact():
        with pytest.raises(NoCompliantModelRouteError) as raised:
            await completion_with_fallback(messages=[{"role": "user", "content": "hello"}],
                temperature=0.1, max_tokens=64, runtime_path=runtime_path, request_context=context)
    assert OPENROUTER_RETIRED_REASON in raised.value.reason_codes


@pytest.mark.asyncio
async def test_stream_completion_never_contacts_openrouter(async_db):
    from src.llm_runtime import stream_completion_with_fallback
    context = _legacy_context("chat_agent", streaming=True)
    with _no_provider_contact():
        with pytest.raises(NoCompliantModelRouteError) as raised:
            async for _delta in stream_completion_with_fallback([{"role": "user", "content": "hello"}],
                    0.1, 64, "chat_agent", context):
                pytest.fail("a retired route must not yield")
    assert OPENROUTER_RETIRED_REASON in raised.value.reason_codes


@pytest.mark.asyncio
async def test_preflighted_adapter_cannot_carry_a_retired_decision(async_db):
    """A caller-built allowed decision (screenshot VLM seam) is still denied."""
    from src.model_fabric import RouteDecision, candidate_from_profile, run_preflighted_adapter
    from src.model_fabric.hooks import PersistedRouteReceiptHooks
    candidate = candidate_from_profile(_profile())
    decision = RouteDecision(candidate, "d" * 64, "decision", (), "attempt:x", "replay:x", "route:x", ())
    called = []

    async def adapter(_candidate, _fallback):
        called.append(True)

    with _no_provider_contact():
        with pytest.raises(NoCompliantModelRouteError) as raised:
            await run_preflighted_adapter(context=_context(), decision=decision, adapter=adapter,
                hooks=PersistedRouteReceiptHooks())
    assert called == [] and raised.value.reason_codes == (OPENROUTER_RETIRED_REASON,)


@pytest.mark.asyncio
async def test_screenshot_vision_never_contacts_openrouter(tmp_path, monkeypatch):
    from src.observer import screenshot_semantic_analysis as analysis
    monkeypatch.setattr(settings, "screen_analysis_provider", "openrouter")
    monkeypatch.setattr(settings, "screen_analysis_model", "openrouter/fixture/vision")
    image = tmp_path / "capture.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    with _no_provider_contact():
        assert analysis.screenshot_semantic_analysis_enabled() is False
        assert await analysis.analyze_screenshot_image(image, {"image_sha256": "a" * 64}) is None
        with pytest.raises(analysis.ScreenshotSemanticAnalysisError, match=OPENROUTER_RETIRED_REASON):
            await analysis._analyze_with_openrouter(image, {"image_sha256": "a" * 64})


def test_embeddings_never_contact_openrouter():
    from src.memory.embedder import EmbeddingConfigurationError, embed, embed_batch
    with _no_provider_contact():
        for call in (lambda: embed("hello"), lambda: embed_batch(["a", "b"])):
            with pytest.raises(EmbeddingConfigurationError) as raised:
                call()
            assert getattr(raised.value, "reason_code", None) == OPENROUTER_RETIRED_REASON or OPENROUTER_RETIRED_REASON in str(raised.value)


def test_governed_transport_fence_refuses_openrouter_endpoint():
    from src.model_fabric.retirement import assert_openrouter_contact_allowed
    with pytest.raises(ProviderRetiredError):
        assert_openrouter_contact_allowed(api_base="https://openrouter.ai/api/v1")
    with pytest.raises(ProviderRetiredError):
        assert_openrouter_contact_allowed(model_id="openrouter/anthropic/claude")
    assert_openrouter_contact_allowed(provider_kind="near", api_base="https://cloud-api.near.ai/v1")


# ── Admission and liabilities ────────────────────────────────────


@pytest.mark.asyncio
async def test_admission_denies_new_openrouter_and_old_unknown_still_settles(accounting_db):
    from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_inference_accounting import request, setup_configuration
    repository = DurableJobRepository()
    # Historical state: an OpenRouter call contacted the provider before
    # retirement and returned no authoritative cost.
    with patch.object(retirement, "_OPENROUTER_RETIRED", False):
        setup_configuration(ceiling=100, bound=100)
        await repository.ensure_inference_ledger()

        async def no_cost():
            return {"id": "gen-fixture", "usage": {"prompt_tokens": 5}}
        await RemoteInferenceAdmissionBroker(durable_accounting=True).execute(request("historical"), no_cost)
    before = await repository.inference_accounting_snapshot()
    row = before["operations"][0]
    assert row["state"] == "unknown" and before["unpriced_requests"] == 1
    calls = []

    async def transport():
        calls.append(True)
        return {"id": "must-not-run"}
    with pytest.raises(Exception) as raised:
        await RemoteInferenceAdmissionBroker(durable_accounting=True).execute(request("after-retirement"), transport)
    assert calls == []
    assert OPENROUTER_RETIRED_REASON in repr(raised.value) or OPENROUTER_RETIRED_REASON in str(getattr(raised.value, "code", ""))
    # The pre-existing Unknown liability is untouched and still reconcilable.
    middle = await repository.inference_accounting_snapshot()
    assert [item["operation_id"] for item in middle["operations"]] == [row["operation_id"]]
    assert middle["unpriced_requests"] == 1
    settled = await repository.settle_inference_cost(row["operation_id"], job_id=row["job_id"],
        expected_revision=row["revision"], actual_cost_microusd=12, evidence_digest="b" * 64,
        operator_id="operator:settings-owner", idempotency_key="retired-settlement")
    assert settled["state"] == "settled"
    after = await repository.inference_accounting_snapshot()
    assert after["unpriced_requests"] == 0 and after["spent_microusd"] == 12


@pytest.mark.asyncio
async def test_retired_denial_on_every_broker_entry_leaves_no_waiter_or_lease(accounting_db):
    """Stream, async and sync admission deny promptly and leave the broker idle.

    Regression for the end-of-stack hang: a retired denial must finish the
    caller's task before its provider callback runs, never park it in the
    queue or hold the active slot for a later request.
    """
    import asyncio
    from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionBroker
    from src.workflows.job_runtime import DurableJobRepository
    from tests.test_inference_accounting import request, setup_configuration
    with patch.object(retirement, "_OPENROUTER_RETIRED", False):
        setup_configuration()
        await DurableJobRepository().ensure_inference_ledger()
    broker = RemoteInferenceAdmissionBroker(durable_accounting=True)
    calls = []

    async def stream_provider():
        calls.append("stream")
        yield {"usage": {"cost": "0.000001"}}

    async def async_provider():
        calls.append("async")
        return {"usage": {"cost": "0.000001"}}

    def sync_provider():
        calls.append("sync")
        return {"usage": {"cost": "0.000001"}}

    async def consume():
        return [part async for part in broker.stream(request("retired-stream"), stream_provider)]

    for _round in range(2):
        entries = (consume(), broker.execute(request("retired-async"), async_provider),
            asyncio.to_thread(broker.execute_sync, request("retired-sync"), sync_provider))
        results = await asyncio.wait_for(asyncio.gather(*entries, return_exceptions=True), 10)
        assert all(isinstance(item, Exception) for item in results), results
        assert all(OPENROUTER_RETIRED_REASON in str(item) for item in results), results
        status = await broker.status()
        assert status["active"] is None and status["queued"] == []
        assert status["capacity"]["owners"] in ({}, [])
    assert calls == []
    snapshot = await DurableJobRepository().inference_accounting_snapshot()
    assert snapshot["operations"] == []


from tests.test_inference_accounting import accounting_db  # noqa: E402,F401

# Every test here reaches the database (#1222).
pytestmark = pytest.mark.usefixtures("db")


# ── Lane configuration migration ─────────────────────────────────


def test_lane_migration_is_pure_and_copies_values():
    setup = OpenRouterSetup(model_ids=("openai/gpt-4o-mini",), capabilities=("text",),
        allowed_upstreams=("openai",), egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        cloud_egress_acknowledged=True, spend_ceiling_microusd=25_000, request_cost_bound_microusd=100,
        max_queued=8, max_outstanding_per_owner=4, max_retries=1)
    frozen = repr(setup)
    lane = migrate_inference_lane(setup, None)
    # The lane copies only queue bounds (#1284): no amount is migrated.
    assert lane == InferenceLaneConfig(max_queued=8, max_inflight=1,
        max_outstanding_per_owner=4, max_retries=1)
    assert repr(setup) == frozen
    assert migrate_inference_lane(None, None) is None
    configured = ModelFabricConfiguration(status="ready", openrouter_setup=setup)
    assert effective_inference_lane(configured) == lane
    payload = _configuration_payload(replace(configured, inference_lane=lane))
    assert payload["inference_lane"] == {key: value for key, value in asdict(lane).items()
        if key not in ("spend_ceiling_microusd", "request_reserve_review_microusd")}
    assert _configuration_from_payload(payload).inference_lane == lane
    assert "spend_ceiling_microusd" not in payload["inference_lane"]
    for malformed in ({**asdict(lane), "extra": 1}, {**asdict(lane), "max_inflight": 2},
            {**asdict(lane), "spend_ceiling_microusd": True}):
        with pytest.raises(ValueError):
            _configuration_from_payload({**payload, "inference_lane": malformed})
    # A legacy stored lane amount is read past and written back unchanged.
    legacy = replace(lane, spend_ceiling_microusd=30_000)
    assert _configuration_from_payload({**payload, "inference_lane": asdict(legacy)}).inference_lane == legacy


def test_route_scoped_revoke_keeps_readable_state():
    from src.model_fabric.configuration import OpenRouterRoute
    route = OpenRouterRoute(model_id="openrouter/fixture/text", enabled=True, capabilities=("text",),
        allowed_upstreams=("fixture",), temperature=0.4, max_output_tokens=2048, timeout_seconds=45,
        zero_data_retention=False, request_cost_bound_microusd=100)
    setup = OpenRouterSetup(schema_version="seraph.openrouter.setup.v2", routes={"text": route, "vision": None,
        "embedding": None}, purpose_consents={"vision": 3}, egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        cloud_egress_acknowledged=True, spend_ceiling_microusd=25_000, credential_fingerprint="0123456789ab")
    retired = retire_openrouter_setup(setup)
    assert retired.cloud_egress_acknowledged is False and retired.purpose_consents == {}
    assert retired.routes["text"] == replace(route, enabled=False) and retired.routes["vision"] is None
    assert retired.credential_fingerprint == "0123456789ab"
    assert retire_openrouter_setup(retired) == retired
    # A retired object stays a readable, valid configuration beside the lane.
    configuration = ModelFabricConfiguration(status="ready", openrouter_setup=retired,
        inference_lane=InferenceLaneConfig(spend_ceiling_microusd=25_000))
    assert _configuration_from_payload(_configuration_payload(configuration)).openrouter_setup == retired


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_lane_publication_preserves_ledger_and_revokes_openrouter_routes(client, model_fabric_workspace, keyless_openrouter):
    from src.model_fabric.remote_inference_admission import get_remote_inference_admission_broker
    from src.workflows.job_runtime import durable_job_repository
    with patch.object(retirement, "_OPENROUTER_RETIRED", False):
        saved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
            "openrouter_setup": _v2_setup_payload(api_key="sk-or-retained")})
        assert saved.status_code == 200, saved.text
    path = model_fabric_workspace / "model-fabric-settings.json"
    stored = path.read_bytes()
    before = await durable_job_repository.inference_accounting_snapshot()
    configured = read_model_fabric_configuration()
    assert configured.inference_lane is None
    assert effective_inference_lane(configured) == InferenceLaneConfig(
        max_queued=8, max_inflight=1, max_outstanding_per_owner=4, max_retries=1)
    # Reading (and admission configuration) never writes: the migration is pure.
    effective_provider_profiles({})
    assert get_remote_inference_admission_broker().max_queued == 8
    assert get_remote_inference_admission_broker().max_outstanding_per_owner == 4
    assert get_remote_inference_admission_broker().max_retries == 1
    assert path.read_bytes() == stored

    payload = (await client.get("/api/settings/model-fabric")).json()
    assert read_model_fabric_configuration().inference_lane is None and payload["inference_lane"]["max_queued"] == 8
    assert payload["openrouter_setup"]["status"] == "retired"
    assert payload["openrouter_setup"]["error_code"] == OPENROUTER_RETIRED_REASON
    assert payload["provider_retirement"]["openrouter"]["settlement_available"] is True
    assert payload["inference_block_reason"] == OPENROUTER_RETIRED_REASON and payload["status"] == "blocked"

    # New OpenRouter activation is refused without mutating anything.
    refused = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "openrouter_setup": _v2_setup_payload()})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == OPENROUTER_RETIRED_REASON
    canary = await client.post("/api/settings/model-fabric/canary", json={"profile_id": "openrouter.text", "capability": "text"})
    assert canary.status_code == 409 and canary.json()["detail"]["code"] == OPENROUTER_RETIRED_REASON
    assert path.read_bytes() == stored

    published = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "inference_lane": {"spend_ceiling_microusd": 25_000, "max_queued": 8, "max_inflight": 1,
            "max_outstanding_per_owner": 4, "max_retries": 1}})
    assert published.status_code == 200, published.text
    active = read_model_fabric_configuration()
    assert active.status == "ready" and active.egress_revision == 5 and active.egress_revoked is False
    assert active.inference_lane == effective_inference_lane(configured)
    assert active.openrouter_setup.cloud_egress_acknowledged is False
    assert active.openrouter_setup.purpose_consents == {}
    assert all(route.enabled is False for route in active.openrouter_setup.routes.values() if route is not None)
    assert all(profile.enabled is False for profile in active.profiles if profile.provider_kind == "openrouter")
    # Retained, readable: model ids and credential metadata survive.
    assert active.openrouter_setup.routes["text"].model_id == configured.openrouter_setup.routes["text"].model_id
    assert active.openrouter_setup.credential_fingerprint == configured.openrouter_setup.credential_fingerprint
    after = await durable_job_repository.inference_accounting_snapshot()
    for field in ("status", "deployment_id", "ledger_digest", "operations",
            "spent_microusd", "unpriced_requests"):
        assert after.get(field) == before.get(field), field
    assert read_model_fabric_configuration().inference_lane is not None
    assert "spend_ceiling_microusd" not in published.json()["inference_lane"]

    # A lane save from an older client still carrying an amount is accepted;
    # the amount is dropped and the same ledger is kept (#1284).
    raised = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 5,
        "inference_lane": {"spend_ceiling_microusd": 30_000, "max_queued": 6}})
    assert raised.status_code == 200, raised.text
    assert "spend_ceiling_microusd" not in raised.json()["inference_lane"]
    final = read_model_fabric_configuration()
    assert final.inference_lane.spend_ceiling_microusd is None and final.inference_lane.max_queued == 6
    snapshot = await durable_job_repository.inference_accounting_snapshot()
    assert snapshot["deployment_id"] == before["deployment_id"]
    stale = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 5,
        "inference_lane": {"max_queued": 6}})
    assert stale.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_near_text_keeps_routing_across_lane_publication(client, model_fabric_workspace, keyless_openrouter):
    from src.model_fabric.effective_policy import current_near_text_policy
    from tests.test_near_text_setup_api import save
    assert (await save(client, 1, api_key="sk-near-kept")).status_code == 200
    configured = read_model_fabric_configuration()
    # NEAR text no longer mirrors a lane ceiling (#1284): no lane is invented.
    assert configured.inference_lane is None
    assert configured.near_text.spend_ceiling_microusd is None
    lane = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "inference_lane": {"spend_ceiling_microusd": 40_000}})
    assert lane.status_code == 200, lane.text
    active, digest = current_near_text_policy()
    assert len(digest) == 64
    assert active.near_text.spend_ceiling_microusd is None and active.inference_lane.spend_ceiling_microusd is None
    assert active.near_text.plaintext_egress_consent_revision == active.egress_revision
    assert lane.json()["near_text"]["status"] == "configured"
    # A NEAR save carrying any old amount is accepted; nothing is compared.
    assert (await save(client, 5, spend_ceiling_microusd=25_000)).status_code == 200
    assert read_model_fabric_configuration().near_text.spend_ceiling_microusd is None


# ── Operator surfaces ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_keyless_runtime_status_reports_blocked_not_crash(client):
    response = await client.get("/api/runtime/status")
    assert response.status_code == 200, response.text
    effective = response.json()["effective_runtime"]
    assert effective["inference_ready"] is False
    assert effective["inference_readiness"]["status"] == "blocked"
    assert effective["inference_readiness"]["reasons"][:2] == [OPENROUTER_RETIRED_REASON, "no_active_provider"]
    settings_payload = (await client.get("/api/settings/model-fabric")).json()
    assert settings_payload["inference_block_reason"] == "no_active_provider"
    assert settings_payload["active_inference_provider"] is None


@pytest.mark.asyncio
async def test_screen_analysis_refuses_openrouter_and_tells_daemon_no_cloud_provider(client, model_fabric_workspace):
    from src.observer.screen_analysis_settings import write_screen_analysis_settings
    write_screen_analysis_settings({"enabled": True, "provider": "openrouter", "model": "openrouter/fixture/vision"})
    current = (await client.get("/api/settings/screen-analysis")).json()
    assert current["provider"] == "" and current["model"] == ""
    assert current["provider_blocked_reason"] == OPENROUTER_RETIRED_REASON
    refused = await client.put("/api/settings/screen-analysis", json={"provider": "openrouter"})
    assert refused.status_code == 422 and refused.json()["detail"]["code"] == OPENROUTER_RETIRED_REASON
    cleared = await client.put("/api/settings/screen-analysis", json={"provider": "", "enabled": True})
    assert cleared.status_code == 200 and cleared.json()["provider"] == ""
    stored = json.loads((model_fabric_workspace / "screen-analysis-settings.json").read_text())
    assert "provider_blocked_reason" not in stored


def test_legacy_fixture_is_explicit_opt_in(openrouter_legacy_reenabled):
    assert retirement.openrouter_retired() is False


# ── Critic follow-ups ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_audio_documentation_metadata_reads_never_contact_openrouter(client):
    from src.model_fabric.audio_documentation import DocumentationError, metadata_get, stage
    with _no_provider_contact():
        with pytest.raises(DocumentationError) as raised:
            await metadata_get("https://openrouter.ai/api/v1/key", "sk-management-fixture", 16384)
        assert raised.value.code == OPENROUTER_RETIRED_REASON and raised.value.status == 409
        with pytest.raises(DocumentationError, match=OPENROUTER_RETIRED_REASON):
            await stage(None, None, None)
        # #1179 removed the audio documentation endpoint with voice input.
        response = await client.post("/api/settings/model-fabric/audio-documentation", json={
            "action": "acquire_selected_profile_metadata", "expected_egress_revision": 1,
            "expected_audio_profile_hash": "a" * 64, "metadata_selection_ref": "selection-fixture",
            "expected_metadata_selection_digest": "b" * 64,
            "official_supplement_catalog_id": "openrouter-audio-guide.v1"})
    assert response.status_code in {404, 405}, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_boot_publishes_route_revoke_once_without_touching_ledger(client, model_fabric_workspace, keyless_openrouter):
    from src.model_fabric.configuration import openrouter_route_revoke_status, run_openrouter_route_revoke_at_boot
    from src.model_fabric.effective_policy import current_near_text_policy
    from src.workflows.job_runtime import durable_job_repository
    from tests.test_near_text_setup_api import save
    with patch.object(retirement, "_OPENROUTER_RETIRED", False):
        saved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
            "openrouter_setup": _v2_setup_payload(api_key="sk-or-retained")})
        assert saved.status_code == 200, saved.text
        assert (await save(client, 3, api_key="sk-near-kept")).status_code == 200
    stored = read_model_fabric_configuration()
    assert stored.openrouter_setup.cloud_egress_acknowledged is True
    assert stored.openrouter_setup.purpose_consents and stored.openrouter_setup.routes["text"].enabled
    before = await durable_job_repository.inference_accounting_snapshot()

    with _no_provider_contact():
        first = run_openrouter_route_revoke_at_boot()
    assert first["status"] == "published", first
    revoked = read_model_fabric_configuration()
    assert revoked.status == "ready" and revoked.egress_revision == stored.egress_revision + 2
    assert revoked.egress_revoked is False
    assert revoked.openrouter_setup.cloud_egress_acknowledged is False
    assert revoked.openrouter_setup.purpose_consents == {}
    assert all(route.enabled is False for route in revoked.openrouter_setup.routes.values() if route is not None)
    assert all(not profile.enabled for profile in revoked.profiles if profile.provider_kind == "openrouter")
    assert revoked.inference_lane == effective_inference_lane(stored)
    # NEAR is not fenced: its consent moves to the new revision.
    near, _digest = current_near_text_policy()
    assert near.near_text.plaintext_egress_consent_revision == revoked.egress_revision
    after = await durable_job_repository.inference_accounting_snapshot()
    for field in ("spent_microusd", "deployment_id", "ledger_digest", "revision", "operations"):
        assert after.get(field) == before.get(field), field

    path = model_fabric_workspace / "model-fabric-settings.json"
    published = path.read_bytes()
    second = run_openrouter_route_revoke_at_boot()
    assert second["status"] == "noop" and path.read_bytes() == published
    status = (await client.get("/api/settings/model-fabric")).json()
    assert status["provider_retirement"]["openrouter"]["route_revoke"]["status"] == "noop"
    assert openrouter_route_revoke_status()["status"] == "noop"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_boot_revoke_failure_is_visible_and_never_crashes(client, model_fabric_workspace, keyless_openrouter, monkeypatch):
    from src.model_fabric import configuration
    with patch.object(retirement, "_OPENROUTER_RETIRED", False):
        assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
            "openrouter_setup": _v2_setup_payload()})).status_code == 200
    path = model_fabric_workspace / "model-fabric-settings.json"
    stored = path.read_bytes()

    def broken(*_args, **_kwargs):
        raise RuntimeError("witness unavailable")
    monkeypatch.setattr(configuration, "write_model_fabric_configuration", broken)
    result = configuration.run_openrouter_route_revoke_at_boot()
    assert result == {"status": "degraded", "reason_code": "openrouter_route_revoke_unavailable"}
    assert path.read_bytes() == stored
    status = (await client.get("/api/settings/model-fabric")).json()
    assert status["provider_retirement"]["openrouter"]["route_revoke"]["status"] == "degraded"
    # Retirement still holds at every route without the stored revoke.
    assert effective_workload_policy("chat_agent").allowed_provider_kinds == ()


@pytest.mark.asyncio
async def test_direct_chat_reports_openrouter_retired_reason(client):
    from src.agent.direct_chat import openrouter_route_block_recovery, stream_direct_local_chat
    with _no_provider_contact():
        with patch("src.api.chat.should_use_direct_local_chat", return_value=True), \
                patch("src.api.chat.direct_local_chat_route_error", return_value=None):
            response = await client.post("/api/chat", json={"message": "Hello"})
        with pytest.raises(NoCompliantModelRouteError) as raised:
            async for _delta in stream_direct_local_chat("Hello", runtime_path="chat_agent", is_onboarding=False,
                    session_id="session-retirement"):
                pytest.fail("a retired route must not stream")
    assert raised.value.reason_codes == (OPENROUTER_RETIRED_REASON,)
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["route_reason"] == OPENROUTER_RETIRED_REASON
    assert detail["recovery_action"] == OPENROUTER_RETIRED_REASON
    assert detail["remote_outcome"] == "not_contacted"
    message, _action = openrouter_route_block_recovery(OPENROUTER_RETIRED_REASON)
    assert "OpenRouter is no longer used" in message and "ADR" not in message and "Nothing was sent" in message


@pytest.mark.asyncio
async def test_settings_api_retired_counterparts_for_profiles_canary_and_status(client):
    profile = {"id": "persisted-openrouter", "provider_kind": "openrouter", "model": "anthropic/claude-sonnet-4",
        "api_base": "https://openrouter.ai/api/v1", "secret_env": "OPENROUTER_API_KEY",
        "capabilities": ["text"], "task_class": "interactive_chat"}
    refused = await client.put("/api/settings/model-fabric", json={"profiles": [profile]})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == OPENROUTER_RETIRED_REASON
    for profile_id in ("openrouter", "openrouter-screenshot-vision", "openrouter.embedding"):
        canary = await client.post("/api/settings/model-fabric/canary", json={"profile_id": profile_id, "capability": "text"})
        assert canary.status_code == 409 and canary.json()["detail"]["code"] == OPENROUTER_RETIRED_REASON
    status = (await client.get("/api/settings/model-fabric")).json()
    assert status["status"] == "blocked" and status["status_scope"] == "canonical_inference_routes"
    assert status["near_text_ready"] is False
    runtime = (await client.get("/api/runtime/status")).json()
    assert runtime["effective_runtime"]["inference_readiness"]["status"] == "blocked"
    assert OPENROUTER_RETIRED_REASON in runtime["effective_runtime"]["inference_readiness"]["reasons"]


@pytest.mark.asyncio
async def test_scheduler_caller_records_openrouter_retired(async_db, monkeypatch):
    """An unwrapped scheduler caller records the stable reason, with no contact."""
    from src.observer.screen_repository import screen_observation_repo
    from src.scheduler.jobs import weekly_activity_review as job
    events = []

    async def summary(_week_start):
        return {"total_observations": 3, "by_activity": {"coding": 600}, "by_project": {}, "daily_breakdown": []}

    async def record(**kwargs):
        events.append(kwargs)
    monkeypatch.setattr(screen_observation_repo, "get_weekly_summary", summary)
    monkeypatch.setattr(job, "log_scheduler_job_event", record)
    with _no_provider_contact():
        await job.run_weekly_activity_review()
    assert [event["outcome"] for event in events] == ["failed"]
    assert events[0]["details"]["error"] == OPENROUTER_RETIRED_REASON


async def _stored_openrouter_and_near(client):
    from tests.test_near_text_setup_api import save
    with patch.object(retirement, "_OPENROUTER_RETIRED", False):
        assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
            "openrouter_setup": _v2_setup_payload()})).status_code == 200
        assert (await save(client, 3, api_key="sk-near-kept")).status_code == 200
    return read_model_fabric_configuration()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_boot_revoke_completes_its_own_interrupted_publication(client, model_fabric_workspace, keyless_openrouter, monkeypatch):
    from src.model_fabric import configuration
    from src.model_fabric.effective_policy import current_near_text_policy
    stored = await _stored_openrouter_and_near(client)
    original = configuration.write_model_fabric_configuration
    writes = []

    def crash_after_intermediate(target, **kwargs):
        writes.append(target.egress_revision)
        if len(writes) == 2:
            raise SystemExit("simulated crash between r+1 and r+2")
        return original(target, **kwargs)
    monkeypatch.setattr(configuration, "write_model_fabric_configuration", crash_after_intermediate)
    with pytest.raises(SystemExit):
        configuration.publish_openrouter_route_revoke()
    monkeypatch.setattr(configuration, "write_model_fabric_configuration", original)
    interrupted = read_model_fabric_configuration()
    assert interrupted.status == "ready" and interrupted.egress_revoked is True
    assert interrupted.egress_revision == stored.egress_revision + 1
    assert interrupted.egress_revocation_key == "boot:openrouter_route_revoke:active"

    result = configuration.run_openrouter_route_revoke_at_boot()
    assert result["status"] == "completed", result
    final = read_model_fabric_configuration()
    assert final.egress_revision == stored.egress_revision + 2
    assert final.egress_revoked is False and final.egress_revocation_key is None
    assert final.updated_at is not None
    assert final.openrouter_setup.cloud_egress_acknowledged is False
    near, _digest = current_near_text_policy()
    assert near.near_text.plaintext_egress_consent_revision == final.egress_revision
    assert configuration.run_openrouter_route_revoke_at_boot()["status"] == "noop"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_boot_revoke_reports_foreign_interruption_as_degraded(client, model_fabric_workspace, keyless_openrouter):
    from src.model_fabric import configuration
    stored = await _stored_openrouter_and_near(client)
    # A revoked intermediate carrying this publication's key whose stored
    # routes were not actually retired is not this publication: refuse it.
    configuration.write_model_fabric_configuration(replace(stored, egress_revision=stored.egress_revision + 1,
        egress_revoked=True, egress_revocation_key="boot:openrouter_route_revoke:active"),
        expected_revision=stored.egress_revision)
    path = model_fabric_workspace / "model-fabric-settings.json"
    before = path.read_bytes()
    result = configuration.run_openrouter_route_revoke_at_boot()
    assert result == {"status": "degraded", "reason_code": "openrouter_route_revoke_interrupted"}
    assert path.read_bytes() == before
    status = (await client.get("/api/settings/model-fabric")).json()
    assert status["provider_retirement"]["openrouter"]["route_revoke"]["reason_code"] == "openrouter_route_revoke_interrupted"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_boot_revoke_rereads_under_lock_and_noops_when_another_worker_won(client, model_fabric_workspace, keyless_openrouter, monkeypatch):
    from src.model_fabric import configuration
    await _stored_openrouter_and_near(client)
    assert configuration.publish_openrouter_route_revoke()["status"] == "published"
    published = (model_fabric_workspace / "model-fabric-settings.json").read_bytes()
    # A second worker that read the pre-revoke state before taking the lock
    # re-reads under the lock and does not publish again.
    assert configuration.publish_openrouter_route_revoke()["status"] == "noop"
    assert (model_fabric_workspace / "model-fabric-settings.json").read_bytes() == published


def _boot_revoke_with_near_tee(*, egress_revoked=False, text_consent=7, vision_consent=7):
    """Revision 7, an enabled stored OpenRouter profile and route, and NEAR TEE slots (#1281)."""
    from src.model_fabric.configuration import NEAR_TEE_VISION_ALLOWLIST, NearTeeSetup, NearTeeSlot, OpenRouterRoute
    route = OpenRouterRoute(model_id="openrouter/fixture/text", enabled=True, capabilities=("text",),
        allowed_upstreams=("fixture",), temperature=0.4, max_output_tokens=2048, timeout_seconds=45,
        zero_data_retention=False, request_cost_bound_microusd=100)
    openrouter = OpenRouterSetup(schema_version="seraph.openrouter.setup.v2", routes={"text": route,
        "vision": None, "embedding": None}, egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        cloud_egress_acknowledged=True, spend_ceiling_microusd=25_000, credential_fingerprint="0123456789ab")
    text = NearTeeSlot(model_id="Qwen/Qwen3.8-27B", max_input_tokens=8192, max_output_tokens=1024,
        request_cost_bound_microusd=20_000, enabled=True, purpose_consent_revision=text_consent)
    vision = NearTeeSlot(model_id=sorted(NEAR_TEE_VISION_ALLOWLIST)[0], max_input_tokens=8192,
        max_output_tokens=1024, request_cost_bound_microusd=20_000, enabled=True,
        purpose_consent_revision=vision_consent)
    return ModelFabricConfiguration(status="ready", profiles=(_profile(enabled=True),), openrouter_setup=openrouter,
        near_tee=NearTeeSetup(credential_fingerprint="0123456789ab", slots={"text": text, "vision": vision}),
        inference_lane=InferenceLaneConfig(spend_ceiling_microusd=40_000), egress_revision=7,
        egress_revoked=egress_revoked, egress_revocation_key="operator-revoke" if egress_revoked else None)


def _intermediate(final, base):
    marker = "boot:openrouter_route_revoke:" + ("revoked" if final.egress_revoked else "active")
    return replace(final, egress_revision=base + 1, egress_revoked=True, egress_revocation_key=marker)


def test_boot_revoke_carries_current_near_tee_slot_consent():
    """#1281: the boot revoke (r -> r+2) must not fence a consented NEAR TEE slot."""
    from src.model_fabric.configuration import _boot_revoke_plan, near_tee_slot_block_reason
    configured = _boot_revoke_with_near_tee()
    assert near_tee_slot_block_reason(configured, "text") is None
    plan, final, base = _boot_revoke_plan(configured)
    assert plan == "publish" and base == 7 and final.egress_revision == 9
    assert all(profile.enabled is False for profile in final.profiles if profile.provider_kind == "openrouter")
    assert final.near_tee.slots["text"].purpose_consent_revision == 9
    assert final.near_tee.slots["vision"].purpose_consent_revision == 9
    assert near_tee_slot_block_reason(final, "text") is None
    # Only the consent revision moves; every other slot field is preserved.
    for name in ("text", "vision"):
        assert replace(final.near_tee.slots[name], purpose_consent_revision=None) == replace(
            configured.near_tee.slots[name], purpose_consent_revision=None)
    # The interrupted path completes with the same carried consent.
    intermediate = _intermediate(final, base)
    assert near_tee_slot_block_reason(intermediate, "text") == "provider_policy_revoked"
    completed, completed_final, completed_base = _boot_revoke_plan(intermediate)
    assert completed == "complete" and completed_base == 8 and completed_final.egress_revision == 9
    assert completed_final.near_tee == final.near_tee
    assert near_tee_slot_block_reason(completed_final, "text") is None


@pytest.mark.parametrize("event", ["normal", "crash_before_catalog", "crash_before_final", "catalog_write_error"])
def test_boot_revoke_publishes_near_tee_consent_with_retired_route(model_fabric_workspace, monkeypatch, caplog, event):
    from src.model_fabric import configuration, near_tee_catalog
    from src.model_fabric.configuration import (
        near_tee_profile_for_slot,
        near_tee_slot_block_reason,
        publish_openrouter_route_revoke,
        write_model_fabric_configuration,
    )
    from tests.test_near_tee_text_slot import catalog_record

    write_model_fabric_configuration(_boot_revoke_with_near_tee(vision_consent=6))
    before = read_model_fabric_configuration()
    receipts = {}
    for name, slot in before.near_tee.slots.items():
        profile = near_tee_profile_for_slot(name, slot)
        raw = json.dumps(catalog_record(model=slot.model_id)).encode()
        facts = near_tee_catalog.parse_catalog_record(raw, model_id=slot.model_id)
        reason, required = near_tee_catalog.evaluate_catalog(facts, slot_name=name, slot=slot)
        assert reason is None
        receipts[name] = near_tee_catalog.build_receipt(slot_name=name, slot=slot, profile=profile,
            facts=facts, raw=raw, reason=reason, required=required, revision=before.egress_revision, now=100.0)
    near_tee_catalog.write_catalog_receipts(receipts)
    rebound_receipts = {"text": {**receipts["text"], "configuration_revision": 9}, "vision": receipts["vision"]}
    with _no_provider_contact():
        with monkeypatch.context() as scoped:
            if event in {"crash_before_catalog", "catalog_write_error"}:
                def failed_catalog_write(_receipts):
                    if event == "crash_before_catalog":
                        raise SystemExit("simulated crash before writing the rebound receipt")
                    raise OSError("simulated unreadable catalog directory")

                scoped.setattr(near_tee_catalog, "write_catalog_receipts", failed_catalog_write)
            elif event == "crash_before_final":
                def interrupted_final_write(target, **kwargs):
                    if target.egress_revision == 9:
                        raise SystemExit("simulated crash before the final policy CAS")
                    write_model_fabric_configuration(target, **kwargs)

                scoped.setattr(configuration, "write_model_fabric_configuration", interrupted_final_write)
            if event.startswith("crash_"):
                with pytest.raises(SystemExit):
                    publish_openrouter_route_revoke()
                intermediate = read_model_fabric_configuration()
                assert intermediate.egress_revision == 8 and intermediate.egress_revoked is True
                assert near_tee_catalog.read_catalog_receipts() == (
                    rebound_receipts if event == "crash_before_final" else receipts
                )
            else:
                assert publish_openrouter_route_revoke() == {"status": "published", "reason_code": None, "revision": 9}
        if event.startswith("crash_"):
            assert publish_openrouter_route_revoke() == {"status": "completed", "reason_code": None, "revision": 9}
        after = read_model_fabric_configuration()
        assert after.status == "ready"
        assert after.egress_revision == 9 and after.egress_revoked is False
        assert after.openrouter_setup is not None and after.openrouter_setup.cloud_egress_acknowledged is False
        assert after.profiles == tuple(replace(profile, enabled=False) for profile in before.profiles)
        assert near_tee_slot_block_reason(after, "text") is None
        assert after.near_tee.slots["text"].purpose_consent_revision == after.egress_revision
        assert near_tee_slot_block_reason(after, "vision") == "near_tee_purpose_consent_required"
        active_profile = near_tee_profile_for_slot("text", after.near_tee.slots["text"])
        catalog_block = near_tee_catalog.catalog_receipt_block_reason("text", active_profile, revision=9)
        if event == "catalog_write_error":
            assert catalog_block == near_tee_catalog.RECEIPT_STALE
            assert near_tee_catalog.read_catalog_receipts() == receipts
            assert "Affected slots need a current catalog check." in caplog.text
        else:
            assert catalog_block is None
            assert near_tee_catalog.read_catalog_receipts() == rebound_receipts
        assert publish_openrouter_route_revoke()["status"] == "noop"
        assert read_model_fabric_configuration() == after


def test_boot_revoke_never_creates_near_tee_slot_consent():
    """A slot whose consent was not current stays blocked; nothing is widened."""
    from src.model_fabric.configuration import _boot_revoke_plan, near_tee_slot_block_reason
    for stale in (None, 6, 9):
        configured = _boot_revoke_with_near_tee(vision_consent=stale)
        plan, final, _base = _boot_revoke_plan(configured)
        assert plan == "publish" and final.egress_revision == 9
        assert final.near_tee.slots["vision"].purpose_consent_revision is None
        assert near_tee_slot_block_reason(final, "vision") == "near_tee_purpose_consent_required"
        # The current sibling is still carried.
        assert near_tee_slot_block_reason(final, "text") is None
    disabled = _boot_revoke_with_near_tee()
    disabled = replace(disabled, near_tee=replace(disabled.near_tee, slots={**disabled.near_tee.slots,
        "text": replace(disabled.near_tee.slots["text"], enabled=False)}))
    _plan, final, _base = _boot_revoke_plan(disabled)
    assert final.near_tee.slots["text"].purpose_consent_revision is None
    assert near_tee_slot_block_reason(final, "text") == "near_tee_slot_disabled"


def test_boot_revoke_does_not_unrevoke_globally_revoked_near_tee():
    """A globally revoked configuration stays revoked and carries no consent."""
    from src.model_fabric.configuration import _boot_revoke_plan, near_tee_slot_block_reason
    configured = _boot_revoke_with_near_tee(egress_revoked=True)
    plan, final, base = _boot_revoke_plan(configured)
    assert plan == "publish" and final.egress_revision == 9
    assert final.egress_revoked is True
    assert all(slot.purpose_consent_revision is None for slot in final.near_tee.slots.values())
    assert near_tee_slot_block_reason(final, "text") == "provider_policy_revoked"
    _completed, completed_final, _completed_base = _boot_revoke_plan(_intermediate(final, base))
    assert completed_final.egress_revoked is True
    assert all(slot.purpose_consent_revision is None for slot in completed_final.near_tee.slots.values())
    # Even if a later operator un-revoke cleared the flag, no slot would be consented.
    assert near_tee_slot_block_reason(replace(completed_final, egress_revoked=False),
        "text") == "near_tee_purpose_consent_required"

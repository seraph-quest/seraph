"""ADR-035 NEAR TEE text slot (PR3b): every NEAR request is intercepted here.

No live, paid or catalog network call: the httpx transport is replaced with a
MockTransport that only answers the pinned NEAR host and fails the test on any
other destination (OpenRouter included).
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from dataclasses import replace
import json
import time
from uuid import NAMESPACE_DNS, uuid5

import httpx
import pytest

from config.settings import settings
from src.model_fabric.configuration import (
    NEAR_TEE_TEXT_ALLOWLIST,
    NearTeeSetup,
    NearTeeSlot,
    effective_workload_policy,
    near_tee_profile_for_slot,
    read_model_fabric_configuration,
    validate_near_tee_setup,
    write_model_fabric_configuration,
)
from src.model_fabric.contracts import provider_uncertain_on_error
from src.model_fabric.near_tee import NearTeeError, assert_no_aliasing, near_tee_answer
from src.model_fabric.near_tee_catalog import (
    RECEIPT_STALE,
    catalog_receipt_block_reason,
    evaluate_catalog,
    parse_catalog_record,
    read_catalog_receipts,
    write_catalog_receipts,
)
from src.vault.repository import vault_repository
from tests.model_fabric_support import keyless_openrouter, model_fabric_workspace  # noqa: F401
from tests.support.brokers import use_inference_broker
from tests.support.clock import use_fake_clock
from tests.support.http_clients import async_client_with_transport


TEXT_MODEL = "Qwen/Qwen3.8-27B"
PROVIDER_KEY = "private-intercepted-near-tee-key"
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def slot_payload(**changes):
    body = {"model_id": TEXT_MODEL, "enabled": True, "max_input_tokens": 8192, "max_output_tokens": 1024,
        "timeout_seconds": 20, "request_cost_bound_microusd": 20000, "catalog_ttl_hours": 24,
        "plaintext_provider_egress_acknowledged": True}
    body.update(changes)
    return body


_ABSENT = object()


def catalog_record(model=TEXT_MODEL, *, input_modalities=("text", "image"), output_modalities=("text",),
                   **metadata_changes):
    """The real NEAR ``/v1/model/{id}`` shape (lead's unauthenticated read, 2026-11-13).

    ``_ABSENT`` removes an optional field (e.g. ``isReady`` is absent for
    deepseek-ai/DeepSeek-V4.1-Flash-1017). Qwen/Qwen3.8-27B prices: $0.04/M
    input = {40, 9}, $1.35/M output = {1350, 9}.
    """
    metadata = {"verifiable": True, "contextLength": 262144, "modelDisplayName": "Qwen3.8 27B",
        "modelDescription": "fixture", "ownedBy": "Qwen", "aliases": ["Qwen/Qwen3.8"],
        "providerType": "vllm", "providerConfig": {}, "attestationSupported": True,
        "architecture": {"inputModalities": list(input_modalities), "outputModalities": list(output_modalities)},
        "supportedFeatures": ["tools", "structured_outputs", "reasoning"], "maxOutputLength": 65536,
        "supportedSamplingParameters": ["temperature", "top_p"], "isReady": True}
    metadata.update(metadata_changes)
    metadata = {key: value for key, value in metadata.items() if value is not _ABSENT}
    return {"modelId": model, "inputCostPerToken": {"amount": 40, "scale": 9, "currency": "USD"},
        "outputCostPerToken": {"amount": 1350, "scale": 9, "currency": "USD"},
        "cacheReadCostPerToken": {"amount": 10, "scale": 9, "currency": "USD"},
        "costPerImage": {"amount": 0, "scale": 9, "currency": "USD"}, "metadata": metadata}


def flat_catalog_record():
    """The older flat layout (modalities directly under metadata) must fail closed."""
    record = catalog_record()
    architecture = record["metadata"].pop("architecture")
    record["metadata"].update(architecture)
    record["metadata"]["maxOutputTokens"] = record["metadata"].pop("maxOutputLength")
    return record


class _Stream(httpx.AsyncByteStream):
    def __init__(self, value):
        self.data = json.dumps(value, separators=(",", ":")).encode()

    async def __aiter__(self):
        yield self.data


def _json(value, **kwargs):
    return httpx.Response(200, stream=_Stream(value), **kwargs)


class NearFixture:
    """Intercepted NEAR gateway; records every request and refuses other hosts."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.catalog = catalog_record()
        self.answer: dict = {"role": "assistant", "content": "Report body from the NEAR TEE fixture."}
        self.echo_model: str | None = None
        self.billing_missing = False
        self.cost_nano = 1_500_000
        self.body_id = "chatcmpl-fixture"
        self.finish_reason = "stop"

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.host == "cloud-api.near.ai", f"unexpected provider host {request.url.host}"
        assert request.url.scheme == "https"
        path = request.url.raw_path.decode()
        if request.method == "GET" and path.startswith("/v1/model/"):
            # NEAR accepts the encoded slash; the id is one path segment.
            assert path == "/v1/model/" + self.catalog["modelId"].replace("/", "%2F")
            assert "authorization" not in request.headers
            return _json(self.catalog)
        body = json.loads(request.content)
        if path == "/v1/chat/completions":
            model = self.echo_model or body["model"]
            return _json({"id": self.body_id, "model": model, "choices": [{"index": 0,
                "finish_reason": self.finish_reason, "message": dict(self.answer)}]})
        if path == "/v1/billing/costs":
            if self.billing_missing:
                return httpx.Response(503, stream=_Stream({"error": "unavailable"}))
            return _json({"requests": [{"requestId": str(uuid5(NAMESPACE_DNS, self.body_id)),
                "costNanoUsd": self.cost_nano}]})
        raise AssertionError(f"unexpected NEAR path {path}")

    def install(self, monkeypatch):
        # litellm (and openai) subclass the httpx clients at import: load them against the real classes, so
        # no later test inherits this fixture's transport through them.
        import litellm

        # Still a class: a module that subclasses httpx.AsyncClient may be imported under this patch.
        clients = async_client_with_transport(lambda: httpx.MockTransport(self.handler), base=_REAL_ASYNC_CLIENT)
        monkeypatch.setattr(httpx, "AsyncClient", clients)

        def forbidden(*_args, **_kwargs):
            raise AssertionError("provider transport contacted outside the NEAR fixture")
        # Backstop: every real network transport (sync and async) fails the
        # test, so a client that bypasses the injected MockTransport cannot
        # reach any host; litellm dispatch is refused outright. (Client.send
        # itself stays live because the in-process ASGI test client uses it.)
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
        monkeypatch.setattr(httpx.Client, "post", forbidden)
        monkeypatch.setattr(httpx.Client, "stream", forbidden)
        monkeypatch.setattr(litellm, "completion", forbidden)
        monkeypatch.setattr(litellm, "acompletion", forbidden)
        return self


@pytest.fixture(autouse=True)
def isolated_broker(monkeypatch):
    """A fresh process-local broker per test: a blocked Unknown lease left by a
    negative test must never leak into other tests sharing the process."""
    from src import llm_runtime
    from src.api import model_fabric_settings as api
    from src.model_fabric import execution, probe, remote_inference_admission
    broker = remote_inference_admission.RemoteInferenceAdmissionBroker(durable_accounting=True)
    use_inference_broker(monkeypatch, broker)
    return broker


# ── Pure contract checks ─────────────────────────────────────────


def _slot(**changes):
    values = dict(model_id=TEXT_MODEL, max_input_tokens=8192, max_output_tokens=1024,
        request_cost_bound_microusd=20000, enabled=False)
    values.update(changes)
    return NearTeeSlot(**values)


async def test_a_module_that_subclasses_httpx_async_client_imports_under_the_fixture(monkeypatch):
    """#1461 CI: the fixture once replaced httpx.AsyncClient with a function, so importing openai (through
    litellm) under it failed with "function() argument 'code' must be code". The stand-in stays a real
    subclass, and a subclass made under it is still intercepted."""
    fixture = NearFixture().install(monkeypatch)
    namespace: dict = {}
    exec("import httpx\nclass ProviderClient(httpx.AsyncClient):\n    pass\n", namespace)
    provider_client = namespace["ProviderClient"]
    assert issubclass(provider_client, _REAL_ASYNC_CLIENT)
    async with provider_client() as client:
        assert isinstance(client._transport, httpx.MockTransport)
        response = await client.get("https://cloud-api.near.ai/v1/model/"
                                    + fixture.catalog["modelId"].replace("/", "%2F"))
    assert response.status_code == 200 and fixture.requests[-1].url.host == "cloud-api.near.ai"
    # A transport the caller chose is kept; every real one still fails the test.
    async with provider_client(transport=httpx.AsyncHTTPTransport()) as client:
        with pytest.raises(AssertionError, match="outside the NEAR fixture"):
            await client.get("https://example.com/")


def test_setup_is_closed_disabled_by_default_and_allowlisted():
    validate_near_tee_setup(NearTeeSetup())
    assert NearTeeSetup().slots is None
    for model in NEAR_TEE_TEXT_ALLOWLIST:
        validate_near_tee_setup(NearTeeSetup(slots={"text": _slot(model_id=model)}))
    for model in ("anthropic/claude-sonnet-4", "openai/gpt-4o", "z-ai/glm-5.3", "Qwen/Qwen3-VL-30B-A3B-Instruct",
            "openrouter/z-ai/glm-5.3-flash", "z-ai/GLM-5.3-flash"):
        with pytest.raises(ValueError, match="near_tee_model_not_allowlisted"):
            validate_near_tee_setup(NearTeeSetup(slots={"text": _slot(model_id=model)}))
    # Vision (PR4) and embedding (PR3d) are implemented with their own
    # allowlists: a text model is refused on either; unknown slots stay closed.
    for other in ("vision", "embedding"):
        with pytest.raises(ValueError, match="near_tee_model_not_allowlisted"):
            validate_near_tee_setup(NearTeeSetup(slots={other: _slot(model_id="Qwen/Qwen3.6-35B-A3B-FP8")}))
    with pytest.raises(ValueError, match="unsupported NEAR TEE slot"):
        validate_near_tee_setup(NearTeeSetup(slots={"audio": _slot()}))
    with pytest.raises(ValueError):
        validate_near_tee_setup(NearTeeSetup(slots={"text": _slot(max_input_tokens=262_145)}))
    with pytest.raises(ValueError):
        validate_near_tee_setup(NearTeeSetup(slots={"text": _slot(purpose_consent_revision=3)}))
    with pytest.raises(ValueError):
        validate_near_tee_setup(replace(NearTeeSetup(), api_base="https://openrouter.ai/api/v1"))


def test_profile_is_pinned_and_has_no_env_credential(monkeypatch):
    monkeypatch.setenv("NEAR_API_KEY", "env-must-not-be-used")
    profile = near_tee_profile_for_slot("text", _slot(enabled=True))
    assert profile.provider_kind == "near_tee" and profile.id == "near_tee.text"
    assert profile.api_base == "https://cloud-api.near.ai/v1" and profile.model == TEXT_MODEL
    assert profile.api_key == ""
    assert not profile.fallback_models and not profile.follow_redirects
    from src.model_fabric.selector import active_provider_exclusion_reason
    assert active_provider_exclusion_reason(profile) is None
    assert active_provider_exclusion_reason(replace(profile, model="z-ai/glm-5.3")) == "near_tee_model_not_allowlisted"
    assert active_provider_exclusion_reason(replace(profile, api_base="https://evil.example/v1")) == "near_tee_endpoint_not_canonical"
    assert active_provider_exclusion_reason(replace(profile, id="near_tee.other")) == "near_tee_profile_not_slot"


def test_uncertain_on_error_covers_near_tee_and_not_local():
    assert provider_uncertain_on_error("near_tee") is True
    assert provider_uncertain_on_error("openrouter") is True
    assert provider_uncertain_on_error("local") is False


def test_missing_no_aliasing_header_is_rejected_before_contact():
    with pytest.raises(NearTeeError, match="near_tee_no_aliasing_required"):
        assert_no_aliasing({"Authorization": "Bearer x"})
    with pytest.raises(NearTeeError):
        assert_no_aliasing({"x-no-aliasing": "false"})
    assert_no_aliasing({"x-no-aliasing": "true"})


def test_answer_never_uses_reasoning_and_checks_echo():
    payload = {"model": TEXT_MODEL, "choices": [{"finish_reason": "stop", "message": {"role": "assistant",
        "content": "answer", "reasoning_content": "secret chain of thought"}}]}
    assert near_tee_answer(payload, TEXT_MODEL) == ("answer", None)
    reasoning_only = json.loads(json.dumps(payload))
    reasoning_only["choices"][0]["message"]["content"] = ""
    assert near_tee_answer(reasoning_only, TEXT_MODEL) == (None, "near_tee_empty_output")
    reasoning_only["choices"][0]["message"]["content"] = None
    assert near_tee_answer(reasoning_only, TEXT_MODEL) == (None, "near_tee_empty_output")
    # #1167: reasoning that used the whole output bound is a truncation, and
    # the reasoning text still never becomes the answer.
    reasoning_only["choices"][0]["finish_reason"] = "length"
    assert near_tee_answer(reasoning_only, TEXT_MODEL) == (None, "near_tee_output_truncated")
    assert near_tee_answer({**payload, "model": "Qwen/Qwen3-30B-A3B-Instruct-2507"}, TEXT_MODEL) == (None, "near_tee_model_mismatch")
    tools = json.loads(json.dumps(payload))
    tools["choices"][0]["message"]["tool_calls"] = [{"id": "x"}]
    assert near_tee_answer(tools, TEXT_MODEL) == (None, "near_tee_tools_unavailable")


@pytest.mark.parametrize("changes, reason", [
    ({"providerType": "chutes"}, "near_tee_catalog_provider_not_vllm"),
    ({"attestationSupported": False}, "near_tee_catalog_not_attested"),
    ({"verifiable": False}, "near_tee_catalog_not_verifiable"),
    # #1167: an absent isReady is inferred ready only on an attested and
    # verifiable vllm record; an explicit false always blocks.
    ({"isReady": False}, "near_tee_catalog_not_ready"),
    ({"isReady": _ABSENT, "attestationSupported": _ABSENT}, "near_tee_catalog_not_attested"),
    ({"isReady": _ABSENT, "attestationSupported": False}, "near_tee_catalog_not_attested"),
    ({"isReady": _ABSENT, "verifiable": _ABSENT}, "near_tee_catalog_not_verifiable"),
    ({"isReady": _ABSENT, "providerType": _ABSENT}, "near_tee_catalog_provider_not_vllm"),
    ({"input_modalities": ("image",)}, "near_tee_catalog_modality_missing"),
    ({"output_modalities": ("image",)}, "near_tee_catalog_modality_missing"),
    ({"contextLength": 4096}, "near_tee_catalog_context_too_small"),
    ({"maxOutputLength": 512}, "near_tee_catalog_output_too_small"),
])
def test_catalog_failures(changes, reason):
    facts = parse_catalog_record(json.dumps(catalog_record(**changes)).encode(), model_id=TEXT_MODEL)
    assert evaluate_catalog(facts, slot_name="text", slot=_slot(enabled=True))[0] == reason


def test_catalog_unknown_output_limit_and_flat_shape():
    from src.model_fabric.near_tee_catalog import NearTeeCatalogError, UNKNOWN_OUTPUT_LIMIT_CAP
    unknown = parse_catalog_record(json.dumps(catalog_record(maxOutputLength=_ABSENT)).encode(), model_id=TEXT_MODEL)
    assert unknown.max_output_tokens is None
    assert evaluate_catalog(unknown, slot_name="text", slot=_slot(enabled=True))[0] is None
    too_large = _slot(enabled=True, max_output_tokens=UNKNOWN_OUTPUT_LIMIT_CAP + 1, request_cost_bound_microusd=10**8)
    assert evaluate_catalog(unknown, slot_name="text", slot=too_large)[0] == "near_tee_catalog_output_limit_unknown"
    with pytest.raises(NearTeeCatalogError, match="near_tee_catalog_response_invalid"):
        parse_catalog_record(json.dumps(flat_catalog_record()).encode(), model_id=TEXT_MODEL)
    # No silent top-level fallback for metadata fields.
    hoisted = catalog_record(isReady=False)
    hoisted["isReady"] = True
    facts = parse_catalog_record(json.dumps(hoisted).encode(), model_id=TEXT_MODEL)
    assert evaluate_catalog(facts, slot_name="text", slot=_slot(enabled=True))[0] == "near_tee_catalog_not_ready"
    hoisted = catalog_record(isReady=_ABSENT, attestationSupported=_ABSENT)
    hoisted["attestationSupported"] = True
    facts = parse_catalog_record(json.dumps(hoisted).encode(), model_id=TEXT_MODEL)
    assert evaluate_catalog(facts, slot_name="text", slot=_slot(enabled=True))[0] == "near_tee_catalog_not_attested"


def test_catalog_cost_bound_and_shape():
    facts = parse_catalog_record(json.dumps(catalog_record()).encode(), model_id=TEXT_MODEL)
    # 8192 x 0.04/M + 1024 x 1.35/M USD = 327.68 + 1382.4 microUSD -> 1711 (ceil)
    assert evaluate_catalog(facts, slot_name="text", slot=_slot(enabled=True)) == (None, 1711)
    # #1284: a stored legacy bound below the catalog price is read past, never compared.
    assert evaluate_catalog(facts, slot_name="text", slot=_slot(enabled=True, request_cost_bound_microusd=1710)) == (
        None, 1711)
    no_price = catalog_record()
    del no_price["outputCostPerToken"]
    facts = parse_catalog_record(json.dumps(no_price).encode(), model_id=TEXT_MODEL)
    assert evaluate_catalog(facts, slot_name="text", slot=_slot(enabled=True))[0] == "near_tee_catalog_price_missing"
    from src.model_fabric.near_tee_catalog import NearTeeCatalogError
    with pytest.raises(NearTeeCatalogError, match="near_tee_catalog_model_mismatch"):
        parse_catalog_record(json.dumps(catalog_record(model="z-ai/glm-5.3-flash")).encode(), model_id=TEXT_MODEL)
    with pytest.raises(NearTeeCatalogError, match="near_tee_catalog_response_invalid"):
        parse_catalog_record(b'{"modelId":"a","modelId":"b"}', model_id=TEXT_MODEL)


# ── Settings, catalog check, dispatch: real vault/accounting/witness ─────


async def _login(client, monkeypatch):
    monkeypatch.setattr(settings, "operator_auth_allow_unauthenticated_tests", False)
    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-auth-password")
    client.headers["origin"] = "http://localhost:3001"
    login = await client.post("/api/auth/login", json={"password": "fixture-auth-password"})
    assert login.status_code == 200, login.text
    return login.json()


async def _configure(client, **slot_changes):
    lane = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
        "inference_lane": {}})
    assert lane.status_code == 200, lane.text
    saved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "near_tee": {"api_key": PROVIDER_KEY, "slots": {"text": slot_payload(**slot_changes)}}})
    assert saved.status_code == 200, saved.text
    return saved.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_settings_save_is_witnessed_cas_and_local(client, model_fabric_workspace, keyless_openrouter, monkeypatch):
    near = NearFixture().install(monkeypatch)
    assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 1,
        "inference_lane": {}})).status_code == 200
    unlisted = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "near_tee": {"slots": {"text": slot_payload(model_id="anthropic/claude-sonnet-4")}}})
    assert unlisted.status_code == 422 and unlisted.json()["detail"] == "near_tee_model_not_allowlisted"
    unacknowledged = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "near_tee": {"api_key": PROVIDER_KEY, "slots": {"text": slot_payload(plaintext_provider_egress_acknowledged=False)}}})
    assert unacknowledged.status_code == 403
    assert await vault_repository.get("near_api_key") is None
    stale = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 2,
        "near_tee": {"slots": {"text": slot_payload()}}})
    assert stale.status_code == 409
    saved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "near_tee": {"api_key": PROVIDER_KEY, "slots": {"text": slot_payload()}}})
    assert saved.status_code == 200, saved.text
    assert PROVIDER_KEY not in saved.text
    body = saved.json()
    tee = body["near_tee"]
    assert body["egress_revision"] == 5
    assert tee["key_present"] is True and tee["tee_verified"] is False and tee["e2ee"] is False
    assert "not verified by Seraph" in tee["disclosure"] and "plaintext" in tee["disclosure"]
    assert tee["slots"]["text"]["consent_current"] is True
    assert tee["slots"]["text"]["status"] == "configuration_required"
    assert tee["slots"]["text"]["reason_code"] == "near_tee_catalog_receipt_missing"
    assert await vault_repository.get("near_api_key") == PROVIDER_KEY
    assert await vault_repository.get("near_text_api_key") is None
    # GET and PUT stay local: no NEAR contact at all.
    assert (await client.get("/api/settings/model-fabric")).status_code == 200
    assert near.requests == []
    # Unchanged re-save carries consent without a new acknowledgement and keeps the key.
    resaved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 5,
        "near_tee": {"slots": {"text": slot_payload(plaintext_provider_egress_acknowledged=False)}}})
    assert resaved.status_code == 200, resaved.text
    assert resaved.json()["near_tee"]["slots"]["text"]["consent_current"] is True
    # A changed slot needs a fresh acknowledgement.
    changed = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 7,
        "near_tee": {"slots": {"text": slot_payload(max_output_tokens=900, plaintext_provider_egress_acknowledged=False)}}})
    assert changed.status_code == 403
    # Global revoke blocks NEAR TEE and no save resurrects the revoked consent.
    current = read_model_fabric_configuration()
    write_model_fabric_configuration(replace(current, egress_revision=8, egress_revoked=True), expected_revision=7)
    assert effective_workload_policy("end_of_day_goal_report").allowed_provider_kinds == ()
    resurrect = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 8,
        "near_tee": {"slots": {"text": slot_payload(plaintext_provider_egress_acknowledged=False)}}})
    assert resurrect.status_code == 403
    assert near.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_catalog_check_receipts_gate_dispatch(client, model_fabric_workspace, keyless_openrouter, monkeypatch):
    near = NearFixture().install(monkeypatch)
    await _login(client, monkeypatch)
    await _configure(client)
    policy = effective_workload_policy("end_of_day_goal_report")
    assert policy.allowed_provider_kinds == ("near_tee",) and policy.allowed_profile_ids == ("near_tee.text",)
    stale_revision = await client.post("/api/settings/model-fabric/near-tee/catalog-check",
        json={"expected_policy_revision": 4})
    assert stale_revision.status_code == 409 and near.requests == []
    near.catalog = catalog_record(providerType="chutes")
    failed = await client.post("/api/settings/model-fabric/near-tee/catalog-check", json={"expected_policy_revision": 5})
    assert failed.status_code == 200, failed.text
    assert failed.json()["catalog_check"]["text"]["reason_code"] == "near_tee_catalog_provider_not_vllm"
    assert failed.json()["near_tee"]["slots"]["text"]["reason_code"] == "near_tee_catalog_provider_not_vllm"
    near.catalog = catalog_record()
    passed = await client.post("/api/settings/model-fabric/near-tee/catalog-check", json={"expected_policy_revision": 5})
    assert passed.status_code == 200, passed.text
    receipt = passed.json()["catalog_check"]["text"]
    assert receipt["outcome"] == "passed" and receipt["required_cost_microusd"] == 1711
    assert receipt["tee_verified"] is False and receipt["e2ee"] is False and len(receipt["response_sha256"]) == 64
    slot_status = passed.json()["near_tee"]["slots"]["text"]
    assert slot_status["reason_code"] == "proof_missing:health"
    assert slot_status["tee_hosting_label"].startswith("TEE-hosted per NEAR catalog as of ")
    catalog_requests = [request for request in near.requests if request.method == "GET"]
    assert len(catalog_requests) == 2 and all(request.headers["x-no-aliasing"] == "true" for request in catalog_requests)
    assert catalog_requests[0].url.raw_path.decode() == "/v1/model/Qwen%2FQwen3.8-27B"
    assert all(request.method == "GET" for request in near.requests)  # no inference
    profile = near_tee_profile_for_slot("text", read_model_fabric_configuration().near_tee.slots["text"])
    assert catalog_receipt_block_reason("text", profile) is None
    stored = read_catalog_receipts()
    # #1178: the setup receipt does not expire by age; only its binding counts.
    assert catalog_receipt_block_reason("text", profile, now=stored["text"]["checked_at"] + 30 * 24 * 3600) is None
    assert catalog_receipt_block_reason("text", replace(profile, model="z-ai/glm-5.3-flash")) == RECEIPT_STALE
    # A changed slot profile invalidates the receipt (bound to the profile hash).
    saved = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 5,
        "near_tee": {"slots": {"text": slot_payload(max_output_tokens=900)}}})
    assert saved.status_code == 200
    assert saved.json()["near_tee"]["slots"]["text"]["reason_code"] == RECEIPT_STALE


async def _prove_slot(client, near):
    for capability in ("text", "health", "latency_ms"):
        response = await client.post("/api/settings/model-fabric/canary", json={"profile_id": "near_tee.text",
            "capability": capability, "timeout_seconds": 40, "proof_ttl_seconds": 600})
        assert response.status_code == 200, response.text
        assert response.json()["outcome"] == "passed", response.text
    # The text slot has no vision capability check (vision is its own slot).
    unsupported = await client.post("/api/settings/model-fabric/canary", json={"profile_id": "near_tee.text",
        "capability": "vision", "timeout_seconds": 40, "proof_ttl_seconds": 600})
    assert unsupported.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_report_route_reaches_near_transport_with_billing_and_failures(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch, isolated_broker):
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.auth.service import authenticate_session
    from src.llm_runtime import completion_with_fallback, stream_completion_with_fallback
    from src.model_fabric.caller_context import build_canonical_inference_context
    from src.model_fabric.contracts import NoCompliantModelRouteError
    from src.workflows.job_runtime import durable_job_repository

    remote_inference_admission_broker = isolated_broker
    near = NearFixture().install(monkeypatch)
    owner = await _login(client, monkeypatch)
    await _configure(client)
    assert (await client.post("/api/settings/model-fabric/near-tee/catalog-check",
        json={"expected_policy_revision": 5})).status_code == 200
    await _prove_slot(client, near)
    ledger = await durable_job_repository.inference_accounting_snapshot()
    assert ledger["spent_microusd"] == 3 * 1500 and ledger["unpriced_requests"] == 0
    assert {row["profile_id"] for row in ledger["operations"]} == {"near_tee.text"}
    status = (await client.get("/api/settings/model-fabric")).json()
    assert status["near_tee"]["slots"]["text"]["status"] == "ready", status["near_tee"]
    assert status["active_inference_provider"] == "near_tee"
    operator = await authenticate_session(owner["session_id"], touch=False)
    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    messages = [{"role": "user", "content": "Summarize today's fixture activity."}]

    def report_context():
        return build_canonical_inference_context("end_of_day_goal_report", payload=messages,
            output_tokens=900, timeout_seconds=60, principal=operator.principal, session_id=operator.session_id)

    async def report():
        return await completion_with_fallback(messages=messages, temperature=0.4, max_tokens=900,
            runtime_path="end_of_day_goal_report", request_context=report_context())

    try:
        # Screen-derived decision is provider-generic and resolves the NEAR TEE route.
        monkeypatch.setattr(settings, "end_of_day_report_llm_enabled", True)
        from src.scheduler import background_inference
        monkeypatch.setattr(background_inference, "background_inference_job_enabled", lambda _path: True)
        from src.scheduler.screen_llm_policy import screen_derived_llm_decision
        decision = await screen_derived_llm_decision("end_of_day_goal_report")
        assert decision.allowed, decision.reason
        assert decision.runtime_profile == "near_tee.text"
        from src.scheduler.jobs.end_of_day_goal_report import _report_llm_label
        label = _report_llm_label(decision.runtime_profile)
        assert label.startswith(f"near_tee.text:{TEXT_MODEL} (TEE-hosted per NEAR catalog as of ")
        assert "attestation not verified by Seraph" in label and "no end-to-end encryption" in label

        before = len(near.requests)
        near.answer = {"role": "assistant", "content": "Report body from the NEAR TEE fixture.",
            "reasoning_content": "PRIVATE-REASONING-MUST-NOT-LEAK"}
        response = await report()
        assert response.choices[0].message.content == "Report body from the NEAR TEE fixture."
        assert "PRIVATE-REASONING" not in json.dumps(str(response.choices[0].message))
        sent = near.requests[before:]
        assert [request.url.raw_path.decode() for request in sent] == ["/v1/chat/completions", "/v1/billing/costs"]
        assert all(request.headers["x-no-aliasing"] == "true" for request in sent)
        assert all(request.headers["authorization"] == f"Bearer {PROVIDER_KEY}" for request in sent)
        assert all(request.headers["accept-encoding"] == "identity" for request in sent)
        inference_body = json.loads(sent[0].content)
        assert inference_body["model"] == TEXT_MODEL and inference_body["stream"] is False
        assert inference_body["temperature"] == 0.4 and inference_body["max_tokens"] == 900
        snapshot = await durable_job_repository.inference_accounting_snapshot()
        assert snapshot["spent_microusd"] == 4 * 1500 and snapshot["unpriced_requests"] == 0
        row = [item for item in snapshot["operations"] if item["runtime_path"] == "end_of_day_goal_report"]
        assert len(row) == 1 and row[0]["state"] == "settled" and row[0]["profile_id"] == "near_tee.text"
        assert row[0]["actual_cost_microusd"] == 1500

        # Model echo mismatch: contact happened, cost settles, no output adopted, lane free.
        near.echo_model = "Qwen/Qwen3-30B-A3B-Instruct-2507"
        near.body_id = "chatcmpl-mismatch"
        with pytest.raises(NearTeeError, match="near_tee_model_mismatch"):
            await report()
        near.echo_model = None
        snapshot = await durable_job_repository.inference_accounting_snapshot()
        assert snapshot["spent_microusd"] == 5 * 1500 and snapshot["unpriced_requests"] == 0

        # Reasoning with empty answer content is an empty output, never answer text.
        near.answer = {"role": "assistant", "content": "", "reasoning_content": "PRIVATE-REASONING-MUST-NOT-LEAK"}
        near.body_id = "chatcmpl-empty"
        with pytest.raises(NearTeeError, match="near_tee_empty_output") as raised:
            await report()
        assert "PRIVATE-REASONING" not in str(raised.value)
        near.answer = {"role": "assistant", "content": "ok"}

        # Streaming (PR3c) still needs its own capability check: without a
        # streaming proof it is blocked before any contact.
        before = len(near.requests)
        stream_context = build_canonical_inference_context("chat_agent", payload=messages, output_tokens=64,
            timeout_seconds=60, principal=operator.principal, session_id=operator.session_id, streaming=True)
        with pytest.raises(NoCompliantModelRouteError) as streamed:
            async for _delta in stream_completion_with_fallback(messages, 0.2, 64, "chat_agent", stream_context):
                pass
        assert streamed.value.reason_codes == ("proof_missing:streaming",)
        assert len(near.requests) == before

        # #1284: missing billing is "not priced yet": the answer is delivered,
        # the row is unknown and the serial lease is free for the next request.
        near.billing_missing = True
        near.body_id = "chatcmpl-unknown"
        near.answer = {"role": "assistant", "content": "Unpriced report body."}
        response = await report()
        assert response.choices[0].message.content == "Unpriced report body."
        snapshot = await durable_job_repository.inference_accounting_snapshot()
        unknown = [item for item in snapshot["operations"] if item["state"] == "unknown"]
        assert len(unknown) == 1 and unknown[0]["profile_id"] == "near_tee.text"
        assert unknown[0]["actual_cost_microusd"] is None and snapshot["unpriced_requests"] == 1
        receipt = remote_inference_admission_broker.receipt_for(unknown[0]["operation_id"])
        assert receipt.status != "blocked" and not receipt.reconciliation_required
        assert remote_inference_admission_broker._active_operation_id is None
        near.billing_missing = False
        near.body_id = "chatcmpl-after-unknown"
        near.answer = {"role": "assistant", "content": "ok"}
        assert (await report()).choices[0].message.content == "ok"
        # Zero OpenRouter contact on every route: the fixture refuses any other host.
        assert {request.url.host for request in near.requests} == {"cloud-api.near.ai"}
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_rebound_receipt_blocks_before_admission(client, model_fabric_workspace, keyless_openrouter, monkeypatch):
    """A receipt whose binding no longer matches blocks before admission.

    #1178 changed this from an age-based case (25h old receipt) to a binding
    case: age alone never blocks (test_near_tee_no_time_expiry)."""
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.auth.service import authenticate_session
    from src.llm_runtime import completion_with_fallback
    from src.model_fabric.caller_context import build_canonical_inference_context
    from src.model_fabric.contracts import NoCompliantModelRouteError
    from src.workflows.job_runtime import durable_job_repository

    near = NearFixture().install(monkeypatch)
    owner = await _login(client, monkeypatch)
    await _configure(client)
    assert (await client.post("/api/settings/model-fabric/near-tee/catalog-check",
        json={"expected_policy_revision": 5})).status_code == 200
    receipts = read_catalog_receipts()
    receipts["text"]["profile_hash"] = "0" * 64
    write_catalog_receipts(receipts)
    before = len(near.requests)
    operator = await authenticate_session(owner["session_id"], touch=False)
    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    try:
        messages = [{"role": "user", "content": "fixture"}]
        context = build_canonical_inference_context("daily_briefing", payload=messages, output_tokens=200,
            timeout_seconds=60, principal=operator.principal, session_id=operator.session_id)
        with pytest.raises(NoCompliantModelRouteError) as denied:
            await completion_with_fallback(messages=messages, temperature=0.2, max_tokens=200,
                runtime_path="daily_briefing", request_context=context)
        assert denied.value.reason_codes == (RECEIPT_STALE,)
    finally:
        reset_runtime_context(tokens)
    assert len(near.requests) == before
    assert (await durable_job_repository.inference_accounting_snapshot())["operations"] == []


def test_priority_and_lane_bounds_preserved_for_near_tee_contexts():
    from src.model_fabric.gpu_admission import GpuPriority, priority_for_inference_context
    from src.model_fabric.configuration import InferenceLaneConfig, LaneConcurrencyMode, validate_inference_lane
    from types import SimpleNamespace
    chat = SimpleNamespace(runtime_path="chat_agent", workload="interactive")
    report = SimpleNamespace(runtime_path="end_of_day_goal_report", workload="report")
    assert priority_for_inference_context(chat) is GpuPriority.INTERACTIVE_CHAT
    assert priority_for_inference_context(report) is GpuPriority.REPORTS_RESEARCH_MEMORY
    assert GpuPriority.INTERACTIVE_CHAT.rank > GpuPriority.REPORTS_RESEARCH_MEMORY.rank  # chat first
    # S1 (#1673): active lane permits 1..8 concurrent remote slots; rejects >8 and enforces serial=1 in local GPU mode.
    with pytest.raises(ValueError):
        validate_inference_lane(InferenceLaneConfig(max_inflight=9))
    with pytest.raises(ValueError):
        validate_inference_lane(
            InferenceLaneConfig(max_inflight=2, concurrency_mode=LaneConcurrencyMode.SERIAL_LOCAL_GPU.value)
        )


async def _ready_slot(client, monkeypatch):
    """Configure, catalog-check and capability-check the text slot (all intercepted)."""
    from src.auth.service import authenticate_session
    near = NearFixture().install(monkeypatch)
    owner = await _login(client, monkeypatch)
    await _configure(client)
    assert (await client.post("/api/settings/model-fabric/near-tee/catalog-check",
        json={"expected_policy_revision": 5})).status_code == 200
    await _prove_slot(client, near)
    operator = await authenticate_session(owner["session_id"], touch=False)
    return near, operator


def _report_call(operator, *, runtime_path="end_of_day_goal_report"):
    from src.llm_runtime import completion_with_fallback
    from src.model_fabric.caller_context import build_canonical_inference_context
    messages = [{"role": "user", "content": "Summarize today's fixture activity."}]

    async def call():
        context = build_canonical_inference_context(runtime_path, payload=messages, output_tokens=900,
            timeout_seconds=60, principal=operator.principal, session_id=operator.session_id)
        return await completion_with_fallback(messages=messages, temperature=0.4, max_tokens=900,
            runtime_path=runtime_path, request_context=context)
    return call


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_lease_granted_too_late_is_a_never_contacted_denial(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch, isolated_broker):
    """A lease granted with under one second left for the request is denied
    durably before contact: no NEAR request, no Unknown, lease released."""
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.model_fabric import near_tee
    from src.workflows.job_runtime import durable_job_repository

    near, operator = await _ready_slot(client, monkeypatch)
    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    original = near_tee.prepare_near_tee_call
    running = ExitStack()

    async def late_admission(**kwargs):
        call = await original(**kwargs)
        # Preflight passed with a full window; by the time the lease is
        # granted under one second remains for the request itself. Hold the
        # clock seam ahead of real wall time so inference_accounting's
        # datetime.now() checks cannot expire the 0.5s window under CPU load.
        clock = running.enter_context(use_fake_clock(start=time.time() + 600))
        return replace(call, context=replace(call.context, deadline_at=clock.time() + 0.5))
    try:
        monkeypatch.setattr(near_tee, "prepare_near_tee_call", late_admission)
        before = len(near.requests)
        with running:
            with pytest.raises(Exception) as denied:
                await _report_call(operator)()
        assert "near_tee_deadline_insufficient" in repr(denied.value) + repr(denied.value.__cause__)
        assert len(near.requests) == before  # no bytes left for NEAR
        snapshot = await durable_job_repository.inference_accounting_snapshot()
        assert snapshot["unpriced_requests"] == 0
        assert all(row["state"] != "unknown" and row["contact_started_at"] is None
            for row in snapshot["operations"] if row["runtime_path"] == "end_of_day_goal_report")
        assert isolated_broker._active_operation_id is None  # lease released, not blocked
        # The lane is free: the next ordinary call contacts NEAR and succeeds.
        monkeypatch.setattr(near_tee, "prepare_near_tee_call", original)
        response = await _report_call(operator)()
        assert response.choices[0].message.content == "Report body from the NEAR TEE fixture."
    finally:
        reset_runtime_context(tokens)


async def _unknown_operation(near, operator, durable_job_repository, broker):
    """#1284: an unpriced NEAR answer is delivered and frees the lane."""
    near.billing_missing = True
    near.body_id = "chatcmpl-unknown-settle"
    response = await _report_call(operator)()
    assert response.choices[0].message.content == "Report body from the NEAR TEE fixture."
    near.billing_missing = False
    snapshot = await durable_job_repository.inference_accounting_snapshot()
    (row,) = [item for item in snapshot["operations"] if item["state"] == "unknown"]
    assert snapshot["unpriced_requests"] == 1
    receipt = broker.receipt_for(row["operation_id"])
    assert receipt.status != "blocked" and not receipt.reconciliation_required
    assert broker._active_operation_id is None
    return row


async def _settle(client, row):
    return await client.post("/api/settings/model-fabric/accounting/settle", json={
        "operation_id": row["operation_id"], "job_id": row["job_id"], "expected_revision": row["revision"],
        "actual_cost_microusd": 1500, "evidence_digest": "e" * 64, "idempotency_key": "near-tee-manual-settle"})


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
@pytest.mark.parametrize("disable_first", [False, True])
async def test_unpriced_near_tee_operation_charge_can_be_recorded_later(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch, isolated_broker, disable_first):
    """#1284: an unpriced request never held the lane; recording its charge
    later (optional, manual) only fills the history in."""
    from src.approval.runtime import reset_runtime_context, set_runtime_context
    from src.model_fabric.contracts import NoCompliantModelRouteError
    from src.workflows.job_runtime import durable_job_repository

    near, operator = await _ready_slot(client, monkeypatch)
    tokens = set_runtime_context(operator.session_id, "high_risk", trust_principal=operator.principal)
    try:
        row = await _unknown_operation(near, operator, durable_job_repository, isolated_broker)
        if disable_first:
            current = read_model_fabric_configuration().egress_revision
            disabled = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": current,
                "near_tee": {"slots": {"text": slot_payload(enabled=False, plaintext_provider_egress_acknowledged=False)}}})
            assert disabled.status_code == 200, disabled.text
        settled = await _settle(client, row)
        assert settled.status_code == 200, settled.text
        body = settled.json()
        assert body["status"] == "settled", body
        receipt = isolated_broker.receipt_for(row["operation_id"])
        assert receipt.status != "blocked" and not receipt.reconciliation_required
        snapshot = await durable_job_repository.inference_accounting_snapshot()
        assert snapshot["unpriced_requests"] == 0
        (recorded,) = [item for item in snapshot["operations"] if item["operation_id"] == row["operation_id"]]
        assert recorded["state"] == "settled" and recorded["actual_cost_microusd"] == 1500
        before = len(near.requests)
        if disable_first:
            # The lane is free; the disabled slot stays blocked with no contact.
            with pytest.raises(NoCompliantModelRouteError):
                await _report_call(operator)()
            assert len(near.requests) == before
        else:
            near.body_id = "chatcmpl-after-settle"
            response = await _report_call(operator)()
            assert response.choices[0].message.content == "Report body from the NEAR TEE fixture."
            assert len(near.requests) == before + 2
    finally:
        reset_runtime_context(tokens)

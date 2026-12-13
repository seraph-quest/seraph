"""Closed optional NEAR settings with real vault/accounting/witness publication."""

from dataclasses import replace
import json

import pytest

from src.model_fabric.configuration import (
    capture_near_text_credential, read_model_fabric_configuration,
    _configuration_payload,
    write_model_fabric_configuration, effective_workload_policy,
)
from src.model_fabric.effective_policy import current_near_text_policy, current_inference_policy
from src.vault.repository import vault_repository
from tests.model_fabric_support import model_fabric_workspace, keyless_openrouter, _v2_setup_payload


def near_payload(**changes):
    body = {"enabled": True, "max_output_tokens": 256, "timeout_seconds": 45,
        "request_cost_bound_microusd": 1000, "spend_ceiling_microusd": 25000,
        "plaintext_provider_egress_acknowledged": True}
    body.update(changes)
    return body


async def save(client, revision, **changes):
    return await client.put("/api/settings/model-fabric", json={"expected_policy_revision": revision,
        "near_text": near_payload(**changes)})


async def _stored_openrouter_state(*, api_key=None):
    """The historical OpenRouter state a pre-retirement install carried (#1484).

    The settings API refuses new OpenRouter contact, so the stored state is
    written directly, as the file of an older install is; the vault credential
    is stored as the historical save did so retained-credential reads work.
    """
    from src.model_fabric.configuration import (EgressClass, ModelFabricConfiguration,
        OpenRouterRoute, OpenRouterSetup)
    from tests.test_model_fabric_openrouter_policy import _profile

    def route(slot):
        return OpenRouterRoute(model_id=f"fixture/{slot}", enabled=True,
            capabilities={"text": ("text",), "vision": ("text", "vision", "structured_output"),
                "embedding": ("embedding",)}[slot], allowed_upstreams=("fixture",),
            temperature=0.4, max_output_tokens=2048, timeout_seconds=45,
            zero_data_retention=slot != "text", request_cost_bound_microusd=100)

    configuration = ModelFabricConfiguration(status="ready",
        openrouter_setup=OpenRouterSetup(schema_version="seraph.openrouter.setup.v2",
            routes={slot: route(slot) for slot in ("text", "vision", "embedding")},
            purpose_consents={"vision": 1, "embedding": 1},
            data_collection="deny", data_retention_policy="deny",
            egress_class=EgressClass.CLOUD_ALLOWED_FULL, cloud_egress_acknowledged=True,
            spend_ceiling_microusd=25_000, max_queued=8, max_inflight=1,
            max_outstanding_per_owner=4, max_retries=1, credential_fingerprint="0123456789ab"),
        profiles=(_profile(enabled=True),))
    write_model_fabric_configuration(configuration)
    if api_key is not None:
        await vault_repository.store("openrouter_api_key", api_key)
    return read_model_fabric_configuration()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_near_only_bootstrap_and_keyless_readiness(client, model_fabric_workspace, keyless_openrouter):
    response = await save(client, 1)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["openrouter_setup"] is None
    assert result["egress_revision"] == 3
    assert result["near_text"]["status"] == "configuration_required"
    assert result["near_text"]["consent_current"] is True
    assert result["near_text"]["key_present"] is False
    assert result["near_text"]["tee_verified"] is False and result["near_text"]["e2ee"] is False
    assert "ceiling_microusd" not in result["inference_accounting"]
    assert "spend_ceiling_microusd" not in result["near_text"]
    configured, digest = current_near_text_policy()
    assert len(digest) == 64 and configured.near_text.spend_ceiling_microusd is None
    with pytest.raises(PermissionError):
        current_inference_policy()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_omission_preserves_near_and_null_or_simultaneous_save_rejects(client, model_fabric_workspace, keyless_openrouter):
    assert (await save(client, 1, api_key="sk-near-preserved")).status_code == 200
    path = model_fabric_workspace / "model-fabric-settings.json"
    original = path.read_bytes()
    assert (await client.put("/api/settings/model-fabric", json={})).status_code == 200
    assert path.read_bytes() == original
    for field in ("profiles", "workload_policies"):
        assert (await client.put("/api/settings/model-fabric", json={field: []})).status_code == 422
        assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
            "near_text": near_payload(), field: []})).status_code == 422
        assert path.read_bytes() == original
    assert (await client.put("/api/settings/model-fabric", json={"near_text": None})).status_code == 422
    assert (await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "near_text": near_payload(), "openrouter_setup": _v2_setup_payload()})).status_code == 422
    assert path.read_bytes() == original
    assert await vault_repository.get("near_text_api_key") == "sk-near-preserved"
    canary = await client.post("/api/settings/model-fabric/canary", json={"profile_id": "near.text", "capability": "text"})
    assert canary.status_code == 403 and canary.json()["detail"] == "near_text_dedicated_native_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_separate_vault_key_and_capture_revision(client, model_fabric_workspace, keyless_openrouter):
    await vault_repository.store("openrouter_api_key", "sk-or-retained")
    response = await save(client, 1, api_key="sk-near-private")
    assert response.status_code == 200, response.text
    assert "sk-near-private" not in response.text and "sk-or-retained" not in response.text
    near = response.json()["near_text"]
    assert near["status"] == "configured" and near["key_present"]
    assert await vault_repository.get("openrouter_api_key") == "sk-or-retained"
    assert await capture_near_text_credential(expected_revision=3, expected_fingerprint=near["credential_fingerprint"]) == "sk-near-private"
    with pytest.raises(PermissionError):
        await capture_near_text_credential(expected_revision=1, expected_fingerprint=near["credential_fingerprint"])
    assert (await save(client, 3, api_key="", plaintext_provider_egress_acknowledged=False)).status_code == 200
    assert await vault_repository.get("near_text_api_key") == "sk-near-private"
    assert (await save(client, 5, enabled=False, plaintext_provider_egress_acknowledged=False)).status_code == 200
    with pytest.raises(PermissionError):
        current_near_text_policy()
    assert await vault_repository.get("near_text_api_key") == "sk-near-private"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_near_regrant_does_not_resurrect_revoked_or_consent(client, model_fabric_workspace, keyless_openrouter):
    # #1484: the historical OpenRouter state is written directly (the settings
    # API refuses new OpenRouter contact); the near regrant flow runs as before.
    await _stored_openrouter_state(api_key="sk-or-kept")
    assert (await save(client, 1, api_key="sk-near-kept")).status_code == 200
    original = read_model_fabric_configuration()
    write_model_fabric_configuration(replace(original, egress_revision=4, egress_revoked=True), expected_revision=3)
    response = await save(client, 4)
    assert response.status_code == 200, response.text
    active = read_model_fabric_configuration()
    assert active.egress_revision == 6 and not active.egress_revoked
    assert active.openrouter_setup.routes == original.openrouter_setup.routes
    assert active.profiles == original.profiles
    assert active.openrouter_setup.cloud_egress_acknowledged is False
    assert active.openrouter_setup.purpose_consents == {}
    # #1484: the retained setup stays projected as retired, never reactivated.
    assert response.json()["openrouter_setup"]["status"] == "retired"
    assert response.json()["near_text"]["consent_current"] is True
    assert effective_workload_policy("chat_agent").allowed_profile_ids == ()
    with pytest.raises(PermissionError):
        current_inference_policy()
    assert await vault_repository.get("openrouter_api_key") == "sk-or-kept"
    assert await vault_repository.get("near_text_api_key") == "sk-near-kept"
    write_model_fabric_configuration(replace(active, egress_revision=7, egress_revoked=True), expected_revision=6)
    # #1484: a further revocation stales the near consent; the refused
    # OpenRouter save changes nothing and the read reports it blocked.
    refused = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 7,
        "openrouter_setup": _v2_setup_payload()})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "openrouter_retired"
    response = await client.get("/api/settings/model-fabric")
    assert response.status_code == 200, response.text
    assert response.json()["near_text"]["enabled"] is True
    assert response.json()["near_text"]["consent_current"] is False
    assert response.json()["near_text"]["status"] == "blocked"
    with pytest.raises(PermissionError):
        current_near_text_policy()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_disabled_save_keeps_global_revoke_and_vault(client, model_fabric_workspace, keyless_openrouter):
    assert (await save(client, 1, api_key="sk-near-retained")).status_code == 200
    original = read_model_fabric_configuration()
    write_model_fabric_configuration(replace(original, egress_revision=4, egress_revoked=True), expected_revision=3)
    response = await save(client, 4, enabled=False, plaintext_provider_egress_acknowledged=False)
    assert response.status_code == 200, response.text
    assert response.json()["egress_revision"] == 6 and response.json()["egress_revoked"] is True
    assert response.json()["near_text"]["plaintext_egress_consent_revision"] is None
    assert await vault_repository.get("near_text_api_key") == "sk-near-retained"


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
@pytest.mark.parametrize("tamper", ("tampered_legacy_amount", "malformed_near"))
async def test_persisted_mismatch_and_malformed_near_degrade_without_widening_or(client, model_fabric_workspace, keyless_openrouter, tamper):
    # #1484: the historical OpenRouter state is written directly; the tamper
    # targets (legacy amount, malformed near) are the stored-file pins.
    await _stored_openrouter_state()
    assert (await save(client, 1)).status_code == 200
    path = model_fabric_workspace / "model-fabric-settings.json"
    payload = json.loads(path.read_text())
    if tamper == "tampered_legacy_amount":
        payload["near_text"]["spend_ceiling_microusd"] = 30000
    else:
        payload["openrouter_setup"]["cloud_egress_acknowledged"] = False
        payload["near_text"] = {"enabled": True}
    path.write_text(json.dumps(payload))
    original = path.read_bytes()
    configured = read_model_fabric_configuration()
    assert configured.status == "degraded"
    with pytest.raises(PermissionError):
        current_near_text_policy()
    with pytest.raises(PermissionError):
        current_inference_policy()
    assert (await client.get("/api/settings/model-fabric")).status_code == 200
    assert path.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
@pytest.mark.parametrize("change", ({"enabled": 1}, {"max_output_tokens": True}, {"max_output_tokens": 1025},
    {"timeout_seconds": True}, {"timeout_seconds": 46}, {"request_cost_bound_microusd": 0},
    {"model_id": "other/model"},
    {"api_base": "https://example.com/v1"}, {"credential_ref": "env:OPENROUTER_API_KEY"},
    {"plaintext_egress_consent_revision": 3}, {"plaintext_provider_egress_acknowledged": "true"}))
async def test_closed_near_input_rejects_before_mutation(client, model_fabric_workspace, keyless_openrouter, change):
    response = await save(client, 1, **change)
    assert response.status_code == 422, response.text
    assert not (model_fabric_workspace / "model-fabric-settings.json").exists()
    assert await vault_repository.get("near_text_api_key") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_near_stale_cas_and_missing_ack_do_not_store_key(client, model_fabric_workspace, keyless_openrouter):
    assert (await save(client, 2, api_key="sk-near-stale")).status_code == 409
    assert (await save(client, 1, plaintext_provider_egress_acknowledged=False, api_key="sk-near-stale")).status_code == 403
    assert await vault_repository.get("near_text_api_key") is None
    assert not (model_fabric_workspace / "model-fabric-settings.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_near_preserves_or_slots(client, model_fabric_workspace, keyless_openrouter):
    # #1484: the historical OpenRouter state is written directly (with its
    # vault credential); a near save retains it, and the refused OpenRouter
    # save changes nothing.
    await _stored_openrouter_state(api_key="sk-or-original")
    original = read_model_fabric_configuration()
    assert (await save(client, 1, api_key="sk-near-own")).status_code == 200
    combined = read_model_fabric_configuration()
    # #1484: the near save retains the stored OpenRouter state readably, but
    # the route-scoped revoke retires it: routes disabled, consents dropped,
    # cloud acknowledgement withdrawn, profiles disabled. Model ids, credential
    # metadata and bounds stay readable for reconciliation.
    assert combined.openrouter_setup.routes["text"].model_id == original.openrouter_setup.routes["text"].model_id
    assert combined.openrouter_setup.credential_fingerprint == original.openrouter_setup.credential_fingerprint
    assert all(route.enabled is False for route in combined.openrouter_setup.routes.values() if route is not None)
    assert combined.openrouter_setup.purpose_consents == {}
    assert combined.openrouter_setup.cloud_egress_acknowledged is False
    assert combined.profiles == tuple(replace(profile, enabled=False) for profile in original.profiles)
    assert await vault_repository.get("openrouter_api_key") == "sk-or-original"
    changed = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 3,
        "openrouter_setup": _v2_setup_payload(spend_ceiling_microusd=30000,
            vision_egress_acknowledged=False, embedding_egress_acknowledged=False)})
    assert changed.status_code == 409 and changed.json()["detail"]["code"] == "openrouter_retired"
    after = await client.get("/api/settings/model-fabric")
    assert after.status_code == 200, after.text
    assert "spend_ceiling_microusd" not in after.json()["near_text"]
    assert after.json()["near_text"]["consent_current"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_near_vault_compensation_after_revoked_publication(client, model_fabric_workspace, keyless_openrouter, monkeypatch):
    from src.api import model_fabric_settings as api
    assert (await save(client, 1, api_key="sk-near-original")).status_code == 200
    original = api.write_model_fabric_configuration
    def fail_activation(configuration, **kwargs):
        if not configuration.egress_revoked:
            raise OSError("bounded test publication failure")
        return original(configuration, **kwargs)
    monkeypatch.setattr(api, "write_model_fabric_configuration", fail_activation)
    response = await save(client, 3, api_key="sk-near-replacement")
    assert response.status_code == 503, response.text
    assert await vault_repository.get("near_text_api_key") == "sk-near-original"
    configured = read_model_fabric_configuration()
    assert configured.egress_revoked and configured.egress_revision == 4
    with pytest.raises(PermissionError):
        current_near_text_policy()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_removed_amounts_are_accepted_dropped_and_legacy_slot_bound_is_carried(
        client, model_fabric_workspace, keyless_openrouter):
    """#1284: a client still sending amounts is accepted; none is stored anew or echoed.

    An upgraded install's stored NEAR TEE slot bound is carried while the model
    is unchanged, so its consent (bound to the profile contract) is kept.
    """
    from tests.near_tee_support import NEAR_TEE_TEXT_MODEL, write_near_tee_text_configuration
    write_near_tee_text_configuration(egress_revision=2, request_cost_bound_microusd=20_000)

    def legacy_free(payload):
        text = json.dumps(payload)
        for key in ("spend_ceiling_microusd", "request_cost_bound_microusd", "request_reserve_review_microusd",
                "ceiling_microusd", "remaining_microusd"):
            assert key not in text, key

    legacy_free((await client.get("/api/settings/model-fabric")).json())
    slot = {"model_id": NEAR_TEE_TEXT_MODEL, "enabled": True, "max_input_tokens": 8192, "max_output_tokens": 1024,
        "timeout_seconds": 30, "catalog_ttl_hours": 24, "plaintext_provider_egress_acknowledged": False}
    # A slot save omitting the amount keeps the stored bound and so the consent.
    kept = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 2,
        "near_tee": {"slots": {"text": slot}}})
    assert kept.status_code == 200, kept.text
    assert kept.json()["near_tee"]["slots"]["text"]["consent_current"] is True
    legacy_free(kept.json())
    stored = read_model_fabric_configuration()
    assert stored.near_tee.slots["text"].request_cost_bound_microusd == 20_000
    assert stored.near_tee.slots["text"].purpose_consent_revision == stored.egress_revision == 4
    # A sent slot amount is dropped: the stored legacy bound is unchanged.
    sent = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 4,
        "near_tee": {"slots": {"text": {**slot, "request_cost_bound_microusd": 99}}}})
    assert sent.status_code == 200, sent.text
    assert sent.json()["near_tee"]["slots"]["text"]["consent_current"] is True
    assert read_model_fabric_configuration().near_tee.slots["text"].request_cost_bound_microusd == 20_000
    # Lane and NEAR text amounts are accepted and dropped.
    lane = await client.put("/api/settings/model-fabric", json={"expected_policy_revision": 6,
        "inference_lane": {"spend_ceiling_microusd": 5, "request_reserve_review_microusd": 5}})
    assert lane.status_code == 200, lane.text
    near = await save(client, 8, spend_ceiling_microusd=5, request_cost_bound_microusd=5)
    assert near.status_code == 200, near.text
    final = read_model_fabric_configuration()
    assert final.inference_lane.spend_ceiling_microusd is None
    assert final.inference_lane.request_reserve_review_microusd is None
    assert final.near_text.spend_ceiling_microusd is None and final.near_text.request_cost_bound_microusd is None
    for response in (lane, near, await client.get("/api/settings/model-fabric")):
        legacy_free(response.json())
    stored_text = (model_fabric_workspace / "model-fabric-settings.json").read_text()
    assert '"spend_ceiling_microusd"' not in stored_text
    # The month-review endpoint is gone.
    period = await client.post("/api/settings/model-fabric/accounting/period", json={"expected_revision": 1})
    assert period.status_code in (404, 405)

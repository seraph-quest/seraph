"""Focused policy proof for screen-derived OpenRouter-only reports."""

from unittest.mock import AsyncMock

import pytest

from config.settings import settings
from src.model_fabric.configuration import WorkloadPolicy
from src.scheduler import screen_llm_policy as module
from src.security.trust_contract import EgressClass

# ADR-035 retired OpenRouter by policy. This module pins historical OpenRouter
# mechanics behind the explicit legacy fixture; retirement-blocked behavior is


def _cloud_policy() -> WorkloadPolicy:
    return WorkloadPolicy(
        runtime_path="screenshot_observation_digest",
        egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        cloud_egress_acknowledged=True,
        allowed_provider_kinds=("openrouter",),
        fallback_allowed=False,
        max_cost_microusd=100,
    )


@pytest.mark.asyncio
async def test_digest_gate_is_independent_of_end_of_day_report_flag(monkeypatch):
    monkeypatch.setattr(settings, "end_of_day_report_llm_enabled", False)
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(settings, "openrouter_allowed_upstreams", "anthropic")
    monkeypatch.setattr(module, "resolve_runtime_profile", lambda **_kwargs: "openrouter")
    monkeypatch.setattr(module, "effective_workload_policy", lambda _path: _cloud_policy())
    monkeypatch.setattr(
        module,
        "_openrouter_profile_ready",
        AsyncMock(return_value=(True, "model_fabric_profile_and_proofs_ready")),
    )

    decision = await module.screen_derived_llm_decision("screenshot_observation_digest")

    assert decision.allowed is True
    assert decision.reason == "model_fabric_profile_and_proofs_ready"


@pytest.mark.asyncio
async def test_legacy_provider_flag_cannot_reactivate_local_screen_route(monkeypatch):
    monkeypatch.setattr(settings, "openrouter_provider_only", False)
    monkeypatch.setattr(module, "resolve_runtime_profile", lambda **_kwargs: "local-gemma-report-thinking")
    ready = AsyncMock(return_value=(True, "unexpected"))
    monkeypatch.setattr(module, "_openrouter_profile_ready", ready)

    decision = await module.screen_derived_llm_decision("screenshot_observation_digest")

    assert decision.allowed is False
    assert decision.reason == "openrouter_profile_required"
    ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_own_server_text_slot_admitted_when_ready_and_consented(monkeypatch):
    from types import SimpleNamespace
    from src.model_fabric.configuration import (
        ModelFabricConfiguration,
        OwnServerEndpoint,
        OwnServerSetup,
        OwnServerSlot,
    )

    monkeypatch.setattr(settings, "end_of_day_report_llm_enabled", True)
    monkeypatch.setattr(
        "src.scheduler.background_inference.background_inference_job_enabled",
        lambda _path: True,
    )
    own_policy = WorkloadPolicy(
        runtime_path="end_of_day_goal_report",
        egress_class=EgressClass.CLOUD_ALLOWED_FULL,
        cloud_egress_acknowledged=True,
        allowed_profile_ids=("own_server.text",),
        allowed_provider_kinds=("own_server",),
        fallback_allowed=False,
    )
    monkeypatch.setattr(module, "effective_workload_policy", lambda _path: own_policy)

    endpoint = OwnServerEndpoint(
        base_url="http://127.0.0.1:18081/v1",
        scheme="http",
        host="127.0.0.1",
        port=18081,
        path="/v1",
        addresses=("127.0.0.1",),
        checked_at="2026-12-17T00:00:00+00:00",
        revision=1,
        models=("qwen4-35b-a3b",),
        last_revision=1,
    )
    config = ModelFabricConfiguration(
        status="ready",
        egress_revision=1,
        own_server=OwnServerSetup(
            base_url="http://127.0.0.1:18081/v1",
            slot_providers={"text": "own_server"},
            endpoint_revision_floor=1,
            slots={
                "text": OwnServerSlot(
                    model_id="qwen4-35b-a3b",
                    max_input_tokens=32768,
                    max_output_tokens=2048,
                    enabled=True,
                    timeout_seconds=120.0,
                    purpose_consent_revision=1,
                    consent_endpoint_revision=1,
                )
            },
        ),
    )
    fake_profile = SimpleNamespace(id="own_server.text", model="qwen4-35b-a3b", provider_kind="own_server")
    monkeypatch.setattr("src.model_fabric.configuration.read_model_fabric_configuration", lambda *_args: config)
    monkeypatch.setattr("src.model_fabric.configuration.own_server_endpoint_for", lambda *_args: endpoint)
    monkeypatch.setattr("src.llm_runtime.provider_profiles", lambda: {"own_server.text": fake_profile})
    monkeypatch.setattr(module, "active_provider_exclusion_reason", lambda _p: None)

    decision = await module.screen_derived_llm_decision("end_of_day_goal_report")
    assert decision.allowed is True
    assert decision.reason == "own_server_text_ready"
    assert decision.runtime_profile == "own_server.text"

    disabled_config = ModelFabricConfiguration(
        status="ready",
        egress_revision=1,
        own_server=OwnServerSetup(
            base_url="http://127.0.0.1:18081/v1",
            slot_providers={"text": "own_server"},
            endpoint_revision_floor=1,
            slots={
                "text": OwnServerSlot(
                    model_id="qwen4-35b-a3b",
                    max_input_tokens=32768,
                    max_output_tokens=2048,
                    enabled=False,
                    timeout_seconds=120.0,
                    purpose_consent_revision=1,
                    consent_endpoint_revision=1,
                )
            },
        ),
    )
    # Undo effective_workload_policy mock to prove real empty policy still yields own_server_slot_disabled.
    monkeypatch.undo()
    monkeypatch.setattr(settings, "end_of_day_report_llm_enabled", True)
    monkeypatch.setattr(
        "src.scheduler.background_inference.background_inference_job_enabled",
        lambda _path: True,
    )
    monkeypatch.setattr("src.model_fabric.configuration.read_model_fabric_configuration", lambda *_args: disabled_config)
    monkeypatch.setattr("src.model_fabric.configuration.own_server_endpoint_for", lambda *_args: endpoint)
    blocked_decision = await module.screen_derived_llm_decision("end_of_day_goal_report")
    assert blocked_decision.allowed is False
    assert blocked_decision.reason == "own_server_slot_disabled"

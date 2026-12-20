"""Tests that background screenshot VLM calls cap max_tokens for RTX 3090 tail-latency control (#1624)."""
from __future__ import annotations

from dataclasses import replace

import pytest

from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.model_fabric.configuration import (
    OWN_SERVER_PROVIDER_KIND,
    OwnServerEndpoint,
    OwnServerSetup,
    OwnServerSlot,
    read_model_fabric_configuration,
    write_model_fabric_configuration,
    write_own_server_endpoint,
)
from src.model_fabric.own_server_endpoint import parse_base_url
from src.model_fabric.own_server_vision import (
    BACKGROUND_SCREENSHOT_MAX_OUTPUT_TOKENS,
    prepare_own_server_vision_call,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from tests.model_fabric_support import keyless_openrouter, model_fabric_workspace  # noqa: F401


def _bind_test_principal():
    principal = TrustPrincipal(
        principal_id="operator:vision-cap-test",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        session_id="vision-cap-sess",
        operator_session_id="vision-cap-op-sess",
    )
    return set_runtime_context("vision-cap-sess", "balanced", trust_principal=principal)


def _seed_own_server_vision(*, slot_max_output_tokens: int) -> None:
    base_url = "http://gpu.tail1234.ts.net:18081/v1"
    model = "qwen4-35b-a3b"
    base = parse_base_url(base_url)
    endpoint = OwnServerEndpoint(
        base_url=base_url,
        scheme=base.scheme,
        host=base.host,
        port=base.port,
        path=base.path,
        addresses=("100.101.102.103",),
        checked_at="2026-12-17T00:00:00+00:00",
        revision=1,
        models=(model,),
        last_revision=1,
    )
    write_own_server_endpoint(endpoint)
    config = read_model_fabric_configuration()
    next_rev = config.egress_revision + 1
    setup = OwnServerSetup(
        base_url=base_url,
        slot_providers={"vision": OWN_SERVER_PROVIDER_KIND},
        slots={
            "vision": OwnServerSlot(
                model_id=model,
                max_input_tokens=16384,
                max_output_tokens=slot_max_output_tokens,
                enabled=True,
                timeout_seconds=120,
                reasoning_effort="none",
                purpose_consent_revision=next_rev,
                consent_endpoint_revision=1,
            ),
        },
        credential_fingerprint=None,
        endpoint_revision_floor=1,
    )
    updated = replace(
        config,
        egress_revision=next_rev,
        own_server=setup,
    )
    write_model_fabric_configuration(updated)


@pytest.mark.asyncio
async def test_background_screenshot_vision_caps_max_tokens_at_250(
    model_fabric_workspace,
    keyless_openrouter,
    monkeypatch,
):
    from src.model_fabric import own_server_endpoint

    _seed_own_server_vision(slot_max_output_tokens=32768)

    async def fake_resolve(host: str, port: int):
        return ("100.101.102.103",)

    monkeypatch.setattr(own_server_endpoint, "system_resolver", fake_resolve)

    tokens = _bind_test_principal()
    try:
        call, _structured = await prepare_own_server_vision_call(
            prompt="Summarize screenshot JSON.",
            image_bytes=b"\x89PNG\r\n\x1a\n" + b"0" * 64,
            media_type="image/png",
            width=64,
            height=64,
            response_schema={"type": "object", "properties": {"summary": {"type": "string"}}},
        )
    finally:
        reset_runtime_context(tokens)

    assert BACKGROUND_SCREENSHOT_MAX_OUTPUT_TOKENS == 250
    assert call.body["max_tokens"] == 250
    assert call.context.requirements.output_tokens == 250


@pytest.mark.asyncio
async def test_background_screenshot_vision_respects_lower_slot_limit(
    model_fabric_workspace,
    keyless_openrouter,
    monkeypatch,
):
    from src.model_fabric import own_server_endpoint

    _seed_own_server_vision(slot_max_output_tokens=128)

    async def fake_resolve(host: str, port: int):
        return ("100.101.102.103",)

    monkeypatch.setattr(own_server_endpoint, "system_resolver", fake_resolve)

    tokens = _bind_test_principal()
    try:
        call, _structured = await prepare_own_server_vision_call(
            prompt="Summarize screenshot JSON.",
            image_bytes=b"\x89PNG\r\n\x1a\n" + b"0" * 64,
            media_type="image/png",
            width=64,
            height=64,
            response_schema={"type": "object", "properties": {"summary": {"type": "string"}}},
        )
    finally:
        reset_runtime_context(tokens)

    assert call.body["max_tokens"] == 128
    assert call.context.requirements.output_tokens == 128

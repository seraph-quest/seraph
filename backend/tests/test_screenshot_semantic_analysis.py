"""Focused tests for the screenshot analysis gate.

OpenRouter is retired (#1484); the live vision slots (NEAR TEE, own server)
are covered end to end by ``test_near_tee_vision_slot.py`` and
``test_own_server_vision_embedding.py``.
"""

from __future__ import annotations

import pytest

from config.settings import settings
from src.model_fabric.configuration import WorkloadPolicy
from src.security.trust_contract import EgressClass


@pytest.mark.asyncio
async def test_local_provider_is_hard_disabled_even_when_legacy_flag_is_false(tmp_path, monkeypatch):
    from src.observer import screenshot_semantic_analysis as module

    image = tmp_path / "capture.png"
    image.write_bytes(b"png bytes")
    monkeypatch.setattr(settings, "openrouter_provider_only", False)
    monkeypatch.setattr(settings, "screen_analysis_provider", "local-vlm")

    assert module.screenshot_semantic_analysis_enabled() is False
    assert await module.analyze_screenshot_image(image, {}) is None


def _configure_vision_slot(monkeypatch, provider: str) -> None:
    """Route screenshot analysis to the live ``provider`` vision slot."""
    from src.observer import screenshot_semantic_analysis as module

    profile_id = f"{provider}.vision"
    monkeypatch.setattr(module, "effective_screen_analysis_enabled", lambda: True)
    monkeypatch.setattr(module, "effective_screen_analysis_provider", lambda: provider)
    monkeypatch.setattr(module, "vision_slot_route", lambda: (provider, profile_id, "vision-model"))
    monkeypatch.setattr(
        module,
        "effective_workload_policy",
        lambda _path: WorkloadPolicy(
            "screenshot_image_analysis",
            egress_class=EgressClass.CLOUD_ALLOWED_FULL,
            cloud_egress_acknowledged=True,
            allowed_provider_kinds=(provider,),
            max_cost_microusd=1000,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "reason"),
    [
        ("near_tee", "near_tee_vision_request_too_large"),
        ("own_server", "own_server_request_too_large"),
    ],
)
async def test_oversize_image_is_rejected_before_governed_dispatch(tmp_path, monkeypatch, provider, reason):
    from src.model_fabric import near_tee, near_tee_vision, own_server, own_server_vision
    from src.observer import screenshot_semantic_analysis as module

    image = tmp_path / "large.png"
    image.write_bytes(b"x" * (module.MAX_IMAGE_BYTES + 1))
    _configure_vision_slot(monkeypatch, provider)
    dispatched: list[str] = []

    def refuse(name):
        def _refuse(*_args, **_kwargs):
            dispatched.append(name)
            raise AssertionError("oversize image must be rejected before governed dispatch")
        return _refuse

    monkeypatch.setattr(module, "_run_governed_vlm_adapter", refuse("governed"))
    monkeypatch.setattr(near_tee_vision, "prepare_near_tee_vision_call", refuse("near_tee_prepare"))
    monkeypatch.setattr(near_tee, "near_tee_transport", refuse("near_tee_transport"))
    monkeypatch.setattr(own_server_vision, "prepare_own_server_vision_call", refuse("own_server_prepare"))
    monkeypatch.setattr(own_server, "own_server_transport", refuse("own_server_transport"))

    assert module.screenshot_semantic_analysis_enabled() is True
    assert module.effective_vision_route() == provider
    with pytest.raises(module.ScreenshotSemanticAnalysisError, match=f"remote_inference_blocked:{reason}"):
        await module.analyze_screenshot_image(image, {})
    assert dispatched == []


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["near_tee", "own_server"])
async def test_screenshot_requires_explicit_cloud_policy(tmp_path, monkeypatch, provider):
    from src.observer import screenshot_semantic_analysis as module

    image = tmp_path / "capture.png"
    image.write_bytes(b"png bytes")
    _configure_vision_slot(monkeypatch, provider)
    assert module.screenshot_semantic_analysis_enabled() is True
    monkeypatch.setattr(module, "effective_workload_policy", lambda _path: WorkloadPolicy("screenshot_image_analysis"))

    assert module.screenshot_semantic_analysis_enabled() is False
    assert await module.analyze_screenshot_image(image, {}) is None

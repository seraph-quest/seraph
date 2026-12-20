"""Focused proof for the OpenRouter-only screenshot transport."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from src.model_fabric.configuration import WorkloadPolicy
from src.model_fabric.contracts import ProviderProfile, OPENROUTER_API_BASE
from src.security.trust_contract import EgressClass

# ADR-035 retired OpenRouter by policy. This module pins historical OpenRouter
# mechanics behind the explicit legacy fixture; retirement-blocked behavior is

def _profile() -> ProviderProfile:
    return ProviderProfile(
        id="openrouter-screenshot-vision",
        provider_kind="openrouter",
        model="anthropic/claude-sonnet-4",
        api_base=OPENROUTER_API_BASE,
        secret_env="OPENROUTER_API_KEY",
        options={
            "provider": {
                "only": ["anthropic"],
                "allow_fallbacks": False,
                "require_parameters": True,
                "data_collection": "deny",
                "zdr": True,
            }
        },
        capabilities=("text", "vision", "structured_output"),
        task_class="vision_analysis",
        task_classes=("vision_analysis",),
        context_window_tokens=8192,
        max_output_tokens=1400,
        max_latency_ms=120_000,
        cost_microusd=100,
        cost_source="test",
        cost_source_updated_at=time.time(),
    )

def _analysis_payload() -> dict[str, object]:
    return {
        "schema_version": "seraph.screenshot_analysis.v1",
        "prompt_version": "seraph.screenshot_analysis.prompt.v1",
        "summary": "The operator is reviewing a Seraph test.",
        "detailed_observations": ["A test editor is visible."],
        "activity_type": "reviewing",
        "project": "seraph",
        "applications": ["editor"],
        "visible_artifacts": ["test_openrouter_screenshot.py"],
        "key_visible_text": [],
        "user_intent": "Verify remote screenshot analysis.",
        "goal_alignment": {
            "status": "aligned",
            "goal_refs": [],
            "evidence": [],
            "needle_movement": "pushed",
        },
        "confidence": 0.8,
        "sensitive_content_seen": False,
        "privacy_notes": [],
        "report_tags": ["screenshot"],
    }

def test_screenshot_model_identifier_requires_explicit_openrouter_qualification():
    from src.observer.screen_analysis_settings import normalize_openrouter_model_identifier

    assert normalize_openrouter_model_identifier("openrouter/anthropic/claude-sonnet-4") == (
        "openrouter/anthropic/claude-sonnet-4"
    )
    assert normalize_openrouter_model_identifier("anthropic/claude-sonnet-4") == ""
    assert normalize_openrouter_model_identifier("local/gemma-vision") == ""
    assert normalize_openrouter_model_identifier("openrouter/gemini") == ""

@pytest.mark.asyncio
async def test_openrouter_screenshot_requires_explicit_cloud_policy(tmp_path, monkeypatch):
    from src.observer import screenshot_semantic_analysis as module

    image = tmp_path / "capture.png"
    image.write_bytes(b"png bytes")
    monkeypatch.setattr(module.settings, "screen_analysis_provider", "openrouter")
    monkeypatch.setattr(module.settings, "screen_analysis_model", "openrouter/anthropic/claude-sonnet-4")
    monkeypatch.setattr(module.settings, "openrouter_api_key", "key")
    monkeypatch.setattr(module.settings, "openrouter_provider_only", True)
    monkeypatch.setattr(module.settings, "openrouter_allowed_upstreams", "anthropic")
    monkeypatch.setattr(module.settings, "openrouter_allow_fallbacks", False)
    monkeypatch.setattr(module.settings, "openrouter_require_parameters", True)
    monkeypatch.setattr(module.settings, "openrouter_data_collection", "deny")
    monkeypatch.setattr(module.settings, "openrouter_zero_data_retention", True)
    monkeypatch.setattr(
        module,
        "effective_workload_policy",
        lambda _path: WorkloadPolicy("screenshot_image_analysis"),
    )

    assert module.screenshot_semantic_analysis_enabled() is False
    assert await module.analyze_screenshot_image(image, {}) is None

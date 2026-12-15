"""Shared model-fabric test fixtures (#1484); no provider contact.

Relocated out of the retired OpenRouter setup suite so tests of the current
settings surface keep the deterministic workspace fixture, the keyless
credential fixture and the legacy v2 setup payload without importing the
removed module. The legacy payload and direct historical writes remain the
vehicle for stored OpenRouter-era state (retired-record handling).
"""
from __future__ import annotations

import pytest

from config.settings import settings


@pytest.fixture
def model_fabric_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workspace_dir", str(tmp_path))
    monkeypatch.setenv("SERAPH_WORKSPACE_LIFECYCLE_PATH", str(tmp_path.parent / f"{tmp_path.name}-lifecycle"))
    from src.workspace.production import ProductionWorkspace, prepare_lifecycle_directory
    prepare_lifecycle_directory(ProductionWorkspace(host_root=tmp_path))
    monkeypatch.setattr(settings, "openrouter_provider_only", True)
    monkeypatch.setattr(settings, "openrouter_allowed_upstreams", "anthropic")
    monkeypatch.setattr(settings, "openrouter_allow_fallbacks", False)
    monkeypatch.setattr(settings, "openrouter_require_parameters", True)
    monkeypatch.setattr(settings, "openrouter_data_collection", "deny")
    monkeypatch.setattr(settings, "openrouter_zero_data_retention", True)
    monkeypatch.setattr(settings, "screen_analysis_model", "")
    yield tmp_path


@pytest.fixture
def keyless_openrouter(monkeypatch):
    monkeypatch.setattr(settings, "openrouter_api_key", "")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


def _v2_setup_payload(**overrides):
    """The stored v2 OpenRouter setup shape a pre-retirement install carried.

    Synthetic identities are used only behind intercepted provider boundaries.
    """
    def route(slot):
        return {"model_id": f"fixture/{slot}", "enabled": True,
            "capabilities": {"text": ["text"], "vision": ["text", "vision", "structured_output"], "embedding": ["embedding"]}[slot],
            "allowed_upstreams": ["fixture"], "temperature": 0.4,
            "max_output_tokens": 2048, "timeout_seconds": 45,
            "zero_data_retention": slot != "text", "request_cost_bound_microusd": 100}
    payload = {"schema_version": "seraph.openrouter.setup.v2",
        "routes": {slot: route(slot) for slot in ("text", "vision", "embedding")},
        "data_collection": "deny", "data_retention_policy": "deny",
        "egress_class": "cloud_allowed_full", "cloud_egress_acknowledged": True,
        "vision_egress_acknowledged": True, "embedding_egress_acknowledged": True,
        "spend_ceiling_microusd": 25_000, "max_queued": 8, "max_inflight": 1,
        "max_outstanding_per_owner": 4, "max_retries": 1}
    payload.update(overrides)
    return payload
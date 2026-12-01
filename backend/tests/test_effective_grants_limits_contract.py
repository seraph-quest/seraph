"""The grants inventory carries flat, scalar limits (#1368).

The cockpit's grants panel validates the whole inventory and discards it when
any limit is not null, text, a boolean or a finite number. A NEAR TEE slot used
to add a nested ``slots`` object, so every grant and its revoke control
disappeared behind "Authority metadata is incomplete". No provider is contacted.
"""
from __future__ import annotations

import math
import sys
import types

import pytest

from tests.test_near_tee_text_slot import (  # noqa: F401  (fixtures)
    NearFixture,
    _configure,
    _login,
    isolated_broker,
)
from tests.test_openrouter_setup_api import keyless_openrouter, model_fabric_workspace  # noqa: F401


def cockpit_accepts_limits(limits) -> bool:
    """The rule in frontend/src/components/settings/EffectiveGrantsPanel.tsx."""
    if not isinstance(limits, dict) or len(limits) > 64:
        return False
    return all(
        isinstance(name, str)
        and (value is None or isinstance(value, (str, bool))
             or (isinstance(value, (int, float)) and math.isfinite(value)))
        for name, value in limits.items()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_near_tee_policy_row_keeps_the_inventory_readable(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch):
    NearFixture().install(monkeypatch)
    await _login(client, monkeypatch)
    await _configure(client)

    response = await client.get("/api/extensions/effective-grants")
    assert response.status_code == 200, response.text
    view = response.json()
    assert view["unavailable"] == []
    row = next(grant for grant in view["grants"] if grant["grant_id"] == "provider_policy:near_tee")
    # One flat entry per configured slot, saying whether that slot may be used.
    assert isinstance(row["limits"]["slot_text"], str) and row["limits"]["slot_text"]
    assert "slots" not in row["limits"]
    assert row["controls"] == ["revoke"]
    for grant in view["grants"]:
        assert cockpit_accepts_limits(grant["limits"]), grant["grant_id"]


@pytest.mark.asyncio
async def test_provider_row_with_a_nested_limit_is_unavailable_not_contagious(client, monkeypatch):
    from tests.test_operator_identity import HEADERS, goal

    await _login(client, monkeypatch)
    owned = await goal(client)
    enabled = await client.patch("/api/goals/" + owned["id"], headers=HEADERS,
        json={"proactive_enabled": True, "expected_revision": owned["revision"]})
    assert enabled.status_code == 200, enabled.text

    async def nested(operator):
        return [{"kind": "provider_policy", "grant_id": "provider_policy:near_tee", "record_id": "near_tee",
            "boundary": "inference_egress", "purpose": "fixture", "source": "fixture", "destination": "fixture",
            "state": "active", "revision": 1, "expires_at": None, "origin": "deployment_policy",
            "limits": {"scope": "deployment", "slots": {"text": "active"}},
            "affected_jobs": [], "controls": ["revoke"], "authority_cache": False}]

    module = types.ModuleType("src.model_fabric.effective_policy")
    module.effective_policy_grants = nested
    monkeypatch.setitem(sys.modules, "src.model_fabric.effective_policy", module)

    view = (await client.get("/api/extensions/effective-grants")).json()
    assert view["unavailable"] == ["provider_policy"]
    assert all(grant["kind"] != "provider_policy" for grant in view["grants"])
    kept = next(grant for grant in view["grants"] if grant["grant_id"] == "goal:" + owned["id"])
    assert kept["controls"] == ["revoke"]
    for grant in view["grants"]:
        assert cockpit_accepts_limits(grant["limits"]), grant["grant_id"]

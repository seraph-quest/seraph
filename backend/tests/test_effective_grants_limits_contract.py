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
from tests.model_fabric_support import keyless_openrouter, model_fabric_workspace  # noqa: F401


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


# --- #1368 review follow-ups: one bad provider row skips only itself --------

import logging

from src.extensions import effective_grants as effective_grants_module


def _provider_row(grant_id, **overrides):
    row = {"kind": "provider_policy", "grant_id": grant_id, "record_id": grant_id.split(":")[-1],
        "boundary": "inference_egress", "purpose": "fixture", "source": "fixture", "destination": "fixture",
        "state": "active", "revision": 1, "expires_at": None, "origin": "deployment_policy",
        "limits": {"scope": "deployment", "slot_text": "active"},
        "affected_jobs": [], "controls": ["revoke"], "authority_cache": False}
    row.update(overrides)
    return row


def _install_provider_rows(monkeypatch, rows):
    async def projected(operator):
        if isinstance(rows, Exception):
            raise rows
        return rows
    module = types.ModuleType("src.model_fabric.effective_policy")
    module.effective_policy_grants = projected
    monkeypatch.setitem(sys.modules, "src.model_fabric.effective_policy", module)


@pytest.mark.asyncio
async def test_one_malformed_provider_row_skips_only_itself_and_keeps_the_egress_revoke(client, monkeypatch, caplog):
    await _login(client, monkeypatch)
    _install_provider_rows(monkeypatch, [
        _provider_row("provider_policy:broken", limits={"slots": {"text": "active"}}),
        _provider_row("provider_policy:near_tee"),
    ])
    with caplog.at_level(logging.WARNING, logger=effective_grants_module.__name__):
        view = (await client.get("/api/extensions/effective-grants")).json()
    ids = [grant["grant_id"] for grant in view["grants"]]
    # Fail closed for the bad row only; the NEAR TEE egress revoke stays visible.
    assert "provider_policy:broken" not in ids
    near = next(grant for grant in view["grants"] if grant["grant_id"] == "provider_policy:near_tee")
    assert near["controls"] == ["revoke"]
    assert view["unavailable"] == ["provider_policy"]
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("provider_policy:broken" in message and "limits:value" in message for message in warnings), warnings
    for grant in view["grants"]:
        assert cockpit_accepts_limits(grant["limits"]), grant["grant_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides, check", [
    ({"limits": {f"key_{index}": "x" for index in range(65)}}, "limits:too_many_keys"),
    ({"limits": {"scope": "x" * 2049}}, "limits:value"),
    ({"limits": {"k" * 2049: "x"}}, "limits:name"),
    ({"purpose": "p" * 2049}, "text:purpose"),
    ({"controls": ["revoke", "grant_everything"]}, "controls"),
    ({"affected_jobs": [{"job_id": "j", "state": "s"}]}, "affected_jobs:item"),
])
async def test_provider_rows_meet_the_same_bounds_as_the_cockpit_validator(client, monkeypatch, caplog, overrides, check):
    await _login(client, monkeypatch)
    _install_provider_rows(monkeypatch, [_provider_row("provider_policy:edge", **overrides), _provider_row("provider_policy:near_tee")])
    with caplog.at_level(logging.WARNING, logger=effective_grants_module.__name__):
        view = (await client.get("/api/extensions/effective-grants")).json()
    ids = [grant["grant_id"] for grant in view["grants"]]
    assert "provider_policy:edge" not in ids and "provider_policy:near_tee" in ids
    assert view["unavailable"] == ["provider_policy"]
    assert any(f"failed check {check}" in record.getMessage() for record in caplog.records), [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_a_failing_provider_owner_is_logged_not_swallowed(client, monkeypatch, caplog):
    await _login(client, monkeypatch)
    _install_provider_rows(monkeypatch, RuntimeError("owner down"))
    with caplog.at_level(logging.WARNING, logger=effective_grants_module.__name__):
        view = (await client.get("/api/extensions/effective-grants")).json()
    assert view["unavailable"] == ["provider_policy"]
    assert all(grant["kind"] != "provider_policy" for grant in view["grants"])
    assert any("provider policy owner failed (RuntimeError)" in record.getMessage() for record in caplog.records)


# --- #1368 hardening -------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("overrides, check", [
    ({"kind": "goal"}, "identity:kind"),
    ({"grant_id": "goal:borrowed"}, "identity:grant_id"),
])
async def test_only_provider_policy_rows_pass_through_the_provider_path(client, monkeypatch, caplog, overrides, check):
    await _login(client, monkeypatch)
    edge = _provider_row("provider_policy:edge"); edge.update(overrides)
    _install_provider_rows(monkeypatch, [edge, _provider_row("provider_policy:near_tee")])
    with caplog.at_level(logging.WARNING, logger=effective_grants_module.__name__):
        view = (await client.get("/api/extensions/effective-grants")).json()
    ids = [grant["grant_id"] for grant in view["grants"]]
    assert "provider_policy:near_tee" in ids
    assert "goal:borrowed" not in ids and "provider_policy:edge" not in ids
    assert view["unavailable"] == ["provider_policy"]
    assert any(f"failed check {check}" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_db", ["file"], indirect=True)
async def test_a_blocked_configuration_offers_no_revoke_it_cannot_honour(client, model_fabric_workspace,
        keyless_openrouter, monkeypatch):
    from dataclasses import replace
    import src.model_fabric.effective_policy as effective_policy

    NearFixture().install(monkeypatch)
    await _login(client, monkeypatch)
    await _configure(client)
    ready = (await client.get("/api/extensions/effective-grants")).json()
    row = next(grant for grant in ready["grants"] if grant["grant_id"] == "provider_policy:near_tee")
    assert row["controls"] == ["revoke"]

    real = effective_policy.read_model_fabric_configuration
    monkeypatch.setattr(effective_policy, "read_model_fabric_configuration", lambda: replace(real(), status="incomplete"))
    view = (await client.get("/api/extensions/effective-grants")).json()
    blocked = next(grant for grant in view["grants"] if grant["grant_id"] == "provider_policy:near_tee")
    assert blocked["state"] == "blocked_configuration"
    assert blocked["controls"] == []
    # With no control offered, the inventory's revoke refuses the row before
    # reaching the owner (which would answer 409), and nothing changes.
    revoke = await client.post("/api/extensions/effective-grants/revoke", json={
        "grant_id": "provider_policy:near_tee", "expected_revision": blocked["revision"], "idempotency_key": "hardening-1"})
    assert revoke.status_code == 404, revoke.text
    assert real().egress_revoked is False


# --- #1553 carry-over: one bad MCP row skips only itself ---------------------


def _install_mcp_config(monkeypatch, servers):
    """The process MCP manager with a fixed config; the inventory reads it through the owner."""
    from src.tools import mcp_manager as module
    manager = module.mcp_manager
    for attribute in ("_config", "_tools", "_clients", "_status", "_connection_revisions",
                      "_task_output_guards", "_task_output_block_reasons", "_seam_deferred"):
        monkeypatch.setattr(manager, attribute, {})
    monkeypatch.setattr(manager, "_config_path", None)
    manager._config.update(servers)
    return manager


@pytest.mark.asyncio
async def test_one_malformed_mcp_row_skips_only_itself_and_keeps_the_inventory_readable(client, monkeypatch, caplog):
    await _login(client, monkeypatch)
    _install_mcp_config(monkeypatch, {
        "tracker": {"url": "https://mcp.example.com/mcp", "enabled": False, "allowed_tools": ["search_issues"],
                    "allowed_tools_revision": "garbage"},
        "forgejo": {"url": "https://forgejo.example.com/mcp", "enabled": False, "allowed_tools": ["create_issue"]},
    })
    with caplog.at_level(logging.WARNING, logger=effective_grants_module.__name__):
        view = (await client.get("/api/extensions/effective-grants")).json()
    ids = [grant["grant_id"] for grant in view["grants"]]
    # Fail closed for the bad row only; the healthy MCP row stays visible.
    assert "mcp_server:tracker" not in ids
    kept = next(grant for grant in view["grants"] if grant["grant_id"] == "mcp_server:forgejo")
    assert kept["revision"] == 0 and kept["limits"]["allowed_tools"] == "create_issue"
    assert "mcp_server" in view["unavailable"]
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("tracker" in message and "revision" in message for message in warnings), warnings
    for grant in view["grants"]:
        assert cockpit_accepts_limits(grant["limits"]), grant["grant_id"]


@pytest.mark.asyncio
async def test_a_failing_mcp_owner_is_logged_not_swallowed(client, monkeypatch, caplog):
    await _login(client, monkeypatch)
    manager = _install_mcp_config(monkeypatch, {
        "tracker": {"url": "https://mcp.example.com/mcp", "enabled": False, "allowed_tools": ["search_issues"]},
    })

    def broken():
        raise RuntimeError("owner down")

    monkeypatch.setattr(manager, "get_server_names", broken)
    with caplog.at_level(logging.WARNING, logger=effective_grants_module.__name__):
        view = (await client.get("/api/extensions/effective-grants")).json()
    assert all(grant["kind"] != "mcp_server" for grant in view["grants"])
    assert "mcp_server" in view["unavailable"]
    assert any("MCP allow-list owner failed (RuntimeError)" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_an_oversized_allow_list_or_server_name_stays_within_the_panel_bounds(client, monkeypatch):
    await _login(client, monkeypatch)
    tools = [f"tool_{index:04d}_" + "x" * 60 for index in range(60)]  # joined well past the text bound
    _install_mcp_config(monkeypatch, {
        "tracker": {"url": "https://mcp.example.com/mcp", "enabled": False, "allowed_tools": tools},
        "x" * 2049: {"url": "https://mcp.example.com/mcp", "enabled": False, "allowed_tools": ["search_issues"]},
    })
    view = (await client.get("/api/extensions/effective-grants")).json()
    ids = [grant["grant_id"] for grant in view["grants"]]
    # A server name too long to show breaks the text bound: the row is left off.
    assert "mcp_server:" + "x" * 2049 not in ids
    row = next(grant for grant in view["grants"] if grant["grant_id"] == "mcp_server:tracker")
    assert len(row["limits"]["allowed_tools"]) <= 2048
    assert row["limits"]["allowed_tool_count"] == 60
    assert "more not shown" in row["limits"]["allowed_tools"]
    for grant in view["grants"]:
        assert cockpit_accepts_limits(grant["limits"]), grant["grant_id"]

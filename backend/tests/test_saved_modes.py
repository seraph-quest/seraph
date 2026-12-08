"""Startup with an unreadable profile: modes fall back to the strictest value, never to looser defaults."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from config.settings import settings
from src.db.models import UserProfile
from src.observer.manager import context_manager
from src.profile import service as profile_service
from tests.test_local_no_login import _enable_local_mode, _make_local_sync_client

STRICTEST = {"tool_policy_mode": "safe", "mcp_policy_mode": "disabled", "approval_mode": "high_risk",
             "interruption_mode": "focus", "capture_mode": "on_switch"}
DEFAULTS = {"tool_policy_mode": "full", "mcp_policy_mode": "full", "approval_mode": "high_risk",
            "interruption_mode": "balanced", "capture_mode": "on_switch"}
SAVED = {"tool_policy_mode": "balanced", "mcp_policy_mode": "approval", "approval_mode": "off",
         "interruption_mode": "active", "capture_mode": "detailed"}
ROUTES = [f"/api/settings/{name}" for name in (
    "tool-policy-mode", "mcp-policy-mode", "approval-mode", "interruption-mode")]


def _modes():
    ctx = context_manager.get_context()
    return {name: getattr(ctx, name) for name in STRICTEST}


def _boot(monkeypatch, management_only):
    _enable_local_mode(monkeypatch)
    monkeypatch.setattr(settings, "seraph_management_only", management_only)
    return _make_local_sync_client(monkeypatch)


class _ProfileTable:
    """The real profile read, which fails while ``readable`` is false."""

    def __init__(self, monkeypatch):
        self.readable = False
        self._read = profile_service._get_or_create_profile_record
        monkeypatch.setattr(profile_service, "_get_or_create_profile_record", self)

    async def __call__(self, db):
        if not self.readable:
            raise RuntimeError("database is locked")
        return await self._read(db)


BOOTS = pytest.mark.parametrize("management_only", ["", "node_missing"], ids=["full", "management_only"])


@BOOTS
def test_an_unreadable_profile_starts_strict_and_the_saved_modes_return(monkeypatch, management_only):
    table = _ProfileTable(monkeypatch)
    client, stack, factory = _boot(monkeypatch, management_only)
    try:
        assert _modes() == STRICTEST
        for path in ROUTES:
            assert "could not be read" in client.get(path).json()["reason"], path
        assert _modes() == STRICTEST

        async def save():
            async with factory() as db:
                db.add(UserProfile(id="singleton", **SAVED))
                await db.commit()

        asyncio.run(save())
        table.readable = True
        assert client.get("/api/settings/approval-mode").json() == {"mode": "off"}
        assert _modes() == SAVED
        for path in ROUTES:
            assert "reason" not in client.get(path).json(), path
    finally:
        stack.close()


@BOOTS
def test_a_fresh_install_with_nothing_saved_keeps_the_defaults(monkeypatch, management_only):
    client, stack, _factory = _boot(monkeypatch, management_only)
    try:
        assert _modes() == DEFAULTS
        for path in ROUTES:
            assert "reason" not in client.get(path).json(), path
    finally:
        stack.close()


@pytest.mark.asyncio
async def test_any_profile_read_brings_the_saved_modes_back(async_db):
    async with async_db() as db:
        db.add(UserProfile(id="singleton", **SAVED))
    context_manager.use_strictest_modes()
    assert _modes() == STRICTEST
    await profile_service.get_or_create_profile()
    assert _modes() == SAVED


@pytest.mark.asyncio
async def test_a_choice_made_meanwhile_is_not_overwritten_by_the_saved_one(client, async_db):
    async with async_db() as db:
        db.add(UserProfile(id="singleton", **SAVED))
    context_manager.use_strictest_modes()
    # The old row was read before the operator's change and arrives after it.
    old_row = UserProfile(id="singleton", **SAVED)
    assert (await client.put("/api/settings/approval-mode", json={"mode": "high_risk"})).status_code == 200
    await context_manager.restore_saved_modes(old_row)
    assert _modes() == {**SAVED, "approval_mode": "high_risk"}


@pytest.mark.asyncio
async def test_a_change_after_recovery_is_not_undone_by_a_later_profile_read(async_db):
    async with async_db() as db:
        db.add(UserProfile(id="singleton", **SAVED))
    context_manager.use_strictest_modes()
    await profile_service.get_or_create_profile()
    context_manager.update_tool_policy_mode("safe")
    await profile_service.get_or_create_profile()
    assert context_manager.get_context().tool_policy_mode == "safe"


@pytest.mark.asyncio
async def test_a_refresh_reads_the_profile_again(async_db):
    """Background work recovers too, with no cockpit or chat open."""
    async with async_db() as db:
        db.add(UserProfile(id="singleton", **SAVED))
    context_manager.use_strictest_modes()
    with patch("src.observer.manager._active_observer_definitions", return_value=[]):
        await context_manager.refresh()
    assert _modes() == SAVED


@pytest.mark.asyncio
async def test_a_failed_recovery_never_fails_the_profile_read(async_db):
    async with async_db() as db:
        db.add(UserProfile(id="singleton", **SAVED))
    context_manager.use_strictest_modes()
    with patch("src.observer.insight_queue.insight_queue.restart_expiry", AsyncMock(side_effect=RuntimeError("locked"))):
        assert (await profile_service.get_or_create_profile()).approval_mode == "off"
        assert _modes() == STRICTEST
    await profile_service.get_or_create_profile()
    assert _modes() == SAVED

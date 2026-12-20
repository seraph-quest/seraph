"""The retired VLM wrapper runtime reports a fixed status (ADR-040)."""

import pytest

from src.vlm_runtime import (
    LOCAL_VLM_RETIRED_REASON,
    deferred_vlm_live_probe,
    direct_local_chat_route_error,
    effective_vlm_status,
)


def test_effective_vlm_status_is_retired_whatever_the_environment_says(monkeypatch):
    monkeypatch.setenv("SERAPH_VLM_BASE_URL", "http://192.168.1.26:8001")
    monkeypatch.setenv("SERAPH_VLM_API_KEY", "secret-token")
    status = effective_vlm_status(live_probe=deferred_vlm_live_probe())

    assert status["mode"] == "retired"
    assert status["active"] is False
    assert status["configured"] is False
    assert status["disabled_reason"] == LOCAL_VLM_RETIRED_REASON
    assert status["base_url"] == ""
    assert status["live_probe"]["checked"] is False
    assert status["live_probe"]["reason"] == LOCAL_VLM_RETIRED_REASON
    assert "192.168.1.26" not in str(status)
    assert "secret-token" not in str(status)


@pytest.mark.asyncio
async def test_direct_local_chat_route_error_blocks_legacy_callers():
    assert await direct_local_chat_route_error() == LOCAL_VLM_RETIRED_REASON


@pytest.mark.asyncio
async def test_direct_local_chat_route_error_allows_canonical_path():
    assert await direct_local_chat_route_error(runtime_path="chat_agent") is None


@pytest.mark.asyncio
async def test_direct_local_chat_route_error_keeps_unknown_route_fail_closed():
    assert await direct_local_chat_route_error(runtime_path="legacy_unknown_route") == LOCAL_VLM_RETIRED_REASON

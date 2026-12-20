"""Fail-closed policy coercion regression tests."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.tools.policy import (
    FAIL_CLOSED_MCP_POLICY_MODE,
    FAIL_CLOSED_TOOL_POLICY_MODE,
    get_current_mcp_policy_mode,
    get_current_tool_policy_mode,
    is_tool_allowed,
    normalize_mcp_policy_mode,
    normalize_tool_policy_mode,
)


@pytest.mark.parametrize("bad_mode", [None, "", "invalid", "admin", "FULL"])
def test_normalize_tool_policy_mode_fails_closed(bad_mode):
    assert normalize_tool_policy_mode(bad_mode) == FAIL_CLOSED_TOOL_POLICY_MODE == "safe"


@pytest.mark.parametrize("bad_mode", [None, "", "invalid", "enabled", "FULL"])
def test_normalize_mcp_policy_mode_fails_closed(bad_mode):
    assert normalize_mcp_policy_mode(bad_mode) == FAIL_CLOSED_MCP_POLICY_MODE == "disabled"


def test_get_current_tool_policy_mode_fails_closed_on_error_and_invalid_value():
    with patch("src.tools.policy.context_manager.get_context", side_effect=RuntimeError("boom")):
        assert get_current_tool_policy_mode() == "safe"
    with patch("src.tools.policy.context_manager.get_context", return_value=SimpleNamespace(tool_policy_mode="bogus")):
        assert get_current_tool_policy_mode() == "safe"
    with patch("src.tools.policy.context_manager.get_context", return_value=SimpleNamespace(tool_policy_mode="balanced")):
        assert get_current_tool_policy_mode() == "balanced"


def test_get_current_mcp_policy_mode_fails_closed_on_error_and_invalid_value():
    with patch("src.tools.policy.context_manager.get_context", side_effect=RuntimeError("boom")):
        assert get_current_mcp_policy_mode() == "disabled"
    with patch("src.tools.policy.context_manager.get_context", return_value=SimpleNamespace(mcp_policy_mode="bogus")):
        assert get_current_mcp_policy_mode() == "disabled"
    with patch("src.tools.policy.context_manager.get_context", return_value=SimpleNamespace(mcp_policy_mode="approval")):
        assert get_current_mcp_policy_mode() == "approval"


def test_is_tool_allowed_denies_high_risk_and_mcp_on_missing_or_corrupted_modes():
    assert is_tool_allowed("run_command", "corrupted") is False
    assert is_tool_allowed("run_command", None) is False  # type: ignore[arg-type]
    assert is_tool_allowed("mcp_tool", "full", is_mcp=True, mcp_mode=None) is False
    assert is_tool_allowed("mcp_tool", "full", is_mcp=True, mcp_mode="corrupted") is False
    assert is_tool_allowed("mcp_tool", "full", is_mcp=True, mcp_mode="approval") is True
    assert is_tool_allowed("mcp_tool", "full", is_mcp=True, mcp_mode="full") is True

"""Tests for SQLite FTS5/BM25 tool_search, >70% token reduction, and progressive skill_read."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.agent.factory import create_agent, get_tools
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.runtime_plugins.step_executor import StepExecutor
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.skills.loader import Skill
from src.tools.approval import AuthorityTool
from src.tools.skill_read_tool import SkillReadTool
from src.tools.tool_search_tool import (
    CORE_TOOL_NAMES,
    ToolCatalogIndex,
    ToolSearchTool,
    estimate_tool_schema_tokens,
)


def test_tool_catalog_fts5_ranks_and_survives_punctuation():
    all_tools = get_tools()
    index = ToolCatalogIndex(all_tools)

    hits = index.search("github repo summary", limit=5)
    names = [h.name for h in hits]
    assert "github_repo_summary" in names

    # Limit=0 coerces cleanly (falls back to clamped min 1, not default 8)
    assert len(index.search("github", limit=0)) == 1

    # Punctuation / FTS5 operators in user query must never crash SQLite FTS5.
    weird = index.search('AND OR "git-hub:foo* (bar)"', limit=5)
    assert isinstance(weird, list)


def test_create_agent_achieves_over_70_percent_tool_token_reduction_and_preserves_cordis_surface(db):
    with patch("src.agent.factory.get_model", return_value=MagicMock()):
        agent = create_agent()

    full_tools = list(agent.tools.values())
    prompt_tools = agent.tools_and_managed_agents

    # Full governed catalog remains pinned inside agent.tools; prompt receives only ~10 core tools + final_answer
    assert len(full_tools) > len(prompt_tools)
    assert len([t for t in prompt_tools if t.name != "final_answer"]) <= len(CORE_TOOL_NAMES)
    assert "tool_search" in agent.tools
    assert "skill_read" in agent.tools
    assert isinstance(agent.tools["tool_search"], AuthorityTool)
    assert isinstance(agent.tools["skill_read"], AuthorityTool)
    assert "github_repo_summary" in agent.tools
    assert all(t.name != "github_repo_summary" for t in prompt_tools)

    eager_tokens = estimate_tool_schema_tokens(full_tools)
    lazy_tokens = estimate_tool_schema_tokens(prompt_tools)
    reduction = 1.0 - (lazy_tokens / eager_tokens)
    assert reduction > 0.70, f"expected >70% reduction, got {reduction:.2%}"

    # Verify Cordis StepExecutor.surface() digest is IDENTICAL before and after tool_search activation
    mock_turn = MagicMock()
    mock_turn.sensitive = MagicMock()
    executor = StepExecutor(mock_turn, agent)
    surface_before = executor.surface()

    # Invoking without runtime authority must fail closed
    with pytest.raises(PermissionError):
        agent.tools["tool_search"](query="github_repo_summary", limit=5)

    # Invoking with operator runtime authority activates tool cleanly via AuthorityTool -> AuditedTool
    principal = TrustPrincipal(
        principal_id="operator:test",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        grants=(AuthorityGrant.INGRESS, AuthorityGrant.CAPABILITY_EXECUTE),
        session_id="s-test",
    )
    tokens = set_runtime_context("s-test", "high_risk", trust_principal=principal)
    try:
        result = agent.tools["tool_search"](query="github_repo_summary", limit=5)
    finally:
        reset_runtime_context(tokens)
    assert "github_repo_summary" in result
    assert any(t.name == "github_repo_summary" for t in agent.tools_and_managed_agents)
    assert executor.surface() == surface_before


def test_skill_read_gates_disabled_and_unauthorized_skills(monkeypatch):
    from src.tools import skill_read_tool as srt

    allowed = Skill(
        name="coach-daily",
        description="Run daily check-in.",
        instructions="Step 1: call coach_search_records.",
        requires_tools=["coach_search_records"],
        enabled=True,
    )
    blocked = Skill(
        name="secret-ops",
        description="Manage secrets.",
        instructions="TOP SECRET INSTRUCTIONS",
        requires_tools=["delete_secret"],
        enabled=True,
    )

    disabled = Skill(
        name="disabled-ops",
        description="Disabled skill.",
        instructions="DISABLED SECRET INSTRUCTIONS",
        requires_tools=[],
        enabled=False,
    )

    monkeypatch.setattr(srt.skill_manager, "get_active_skills", lambda _names: [allowed])
    monkeypatch.setattr(
        srt.skill_manager,
        "get_skill",
        lambda n: blocked if n == "secret-ops" else (disabled if n == "disabled-ops" else allowed),
    )

    reader = SkillReadTool(active_tool_names=["coach_search_records"])
    assert "Step 1: call coach_search_records." in reader.forward("coach-daily")
    denied_msg = reader.forward("secret-ops")
    assert "missing required tools: delete_secret" in denied_msg
    assert "TOP SECRET INSTRUCTIONS" not in denied_msg
    disabled_msg = reader.forward("disabled-ops")
    assert "currently disabled" in disabled_msg
    assert "DISABLED SECRET INSTRUCTIONS" not in disabled_msg
    listing = reader.forward("")
    assert "coach-daily" in listing
    assert "secret-ops" not in listing
    assert "disabled-ops" not in listing


def test_active_skill_instructions_non_progressive_includes_body_for_orchestrator(monkeypatch):
    from src.agent import factory

    sample = Skill(
        name="daily-review",
        description="Summarize progress.",
        instructions="FULL SKILL BODY INSTRUCTIONS HERE",
        requires_tools=[],
        enabled=True,
    )
    monkeypatch.setattr(factory.skill_manager, "get_active_skills", lambda _names: [sample])

    progressive_text = factory._active_skill_instructions([], progressive=True)
    assert "skill_read" in progressive_text
    assert "FULL SKILL BODY INSTRUCTIONS HERE" not in progressive_text

    non_progressive_text = factory._active_skill_instructions([], progressive=False)
    assert "FULL SKILL BODY INSTRUCTIONS HERE" in non_progressive_text
    assert "### Skill: daily-review" in non_progressive_text


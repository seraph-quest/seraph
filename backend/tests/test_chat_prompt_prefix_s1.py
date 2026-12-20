"""Deterministic tests for S1 prompt-cache-stable chat prefix (#1673)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from src.agent.factory import (
    STATIC_PREFIX_SECTION_NAMES,
    assemble_prompt_sections,
    create_agent,
)
from src.db.models import MemoryKind
from src.memory.repository import memory_repository
from src.memory.snapshots import (
    CHAT_PREFIX_SNAPSHOT_BUDGETS,
    ChatGuardianPrefix,
    get_cached_chat_guardian_prefix,
    render_bounded_guardian_snapshot,
)
from src.skills.loader import Skill


SOUL_TEXT = (
    "# Soul\n\n"
    "## Identity\n"
    "Builder\n\n"
    "## Goals\n"
    "- Keep Seraph deterministic\n\n"
    "## Values\n"
    "- Clarity over noise"
)


@pytest.mark.asyncio
async def test_chat_prefix_is_byte_identical_across_volatile_turns_and_invalidates_on_forget(async_db):
    assert CHAT_PREFIX_SNAPSHOT_BUDGETS.limit_per_kind == 4
    assert CHAT_PREFIX_SNAPSHOT_BUDGETS.procedural_limit == 8
    assert CHAT_PREFIX_SNAPSHOT_BUDGETS.max_chars == 6000
    assert CHAT_PREFIX_SNAPSHOT_BUDGETS["max_chars"] == 6000

    await memory_repository.create_memory(
        content="Ship Release 3 inference lanes.",
        summary="Ship Release 3 inference lanes",
        kind=MemoryKind.goal,
        importance=0.95,
    )
    secret_memory = await memory_repository.create_memory(
        content="Confidential codename Aurora.",
        summary="Confidential codename Aurora",
        kind=MemoryKind.project,
        importance=0.9,
    )
    await memory_repository.create_memory(
        content="Prefer concise bullet summaries.",
        summary="Prefer concise bullet summaries",
        kind=MemoryKind.procedural,
        importance=0.85,
    )

    prefix_t1 = await get_cached_chat_guardian_prefix("sess-stable", soul_context=SOUL_TEXT)
    assert isinstance(prefix_t1, ChatGuardianPrefix)
    assert "Ship Release 3 inference lanes" in prefix_t1.content
    assert "Confidential codename Aurora" in prefix_t1.content
    assert "Prefer concise bullet summaries" in prefix_t1.content

    # Second call in same session hits cache with identical bytes & hash.
    prefix_t2 = await get_cached_chat_guardian_prefix("sess-stable", soul_context=SOUL_TEXT)
    assert prefix_t2 == prefix_t1

    # Changing volatile observer_context, timestamps, memories, and history keeps
    # static_prefix and cache_prefix_digest byte-identical.
    assembly_turn_1 = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        skill_instructions="## Available Skills\n- **alpha**: Stable skill",
        bounded_guardian_snapshot=prefix_t1.content,
        soul_context=SOUL_TEXT,
        memory_context="- [fact] Turn 1 retrieved fact",
        observer_context="Time: 09:00:01 UTC\nWindow: VS Code — main.py",
        additional_context="User: Good morning",
    )
    assembly_turn_2 = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        skill_instructions="## Available Skills\n- **alpha**: Stable skill",
        bounded_guardian_snapshot=prefix_t2.content,
        soul_context=SOUL_TEXT,
        memory_context="- [fact] Turn 2 completely different recall",
        observer_context="Time: 14:37:59 UTC\nWindow: Terminal — pytest",
        additional_context="User: Good morning\nAssistant: Hi!\nUser: What changed?",
    )

    assert assembly_turn_1.static_prefix == assembly_turn_2.static_prefix
    assert assembly_turn_1.cache_prefix_digest == assembly_turn_2.cache_prefix_digest
    assert assembly_turn_1.instructions.startswith(assembly_turn_1.static_prefix)
    assert assembly_turn_2.instructions.startswith(assembly_turn_2.static_prefix)
    assert assembly_turn_1.volatile_tail != assembly_turn_2.volatile_tail

    # Forget canonical memory -> tombstone revision changes -> immediate invalidation!
    await memory_repository.mark_memory_tombstoned(
        secret_memory.memory_id,
        actor="operator",
        reason="operator_forget",
    )
    prefix_after_forget = await get_cached_chat_guardian_prefix("sess-stable", soul_context=SOUL_TEXT)
    assert prefix_after_forget.tombstone_revision != prefix_t1.tombstone_revision
    assert prefix_after_forget.source_hash != prefix_t1.source_hash
    assert "Confidential codename Aurora" not in prefix_after_forget.content
    assert "Ship Release 3 inference lanes" in prefix_after_forget.content

    assembly_after_forget = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        skill_instructions="## Available Skills\n- **alpha**: Stable skill",
        bounded_guardian_snapshot=prefix_after_forget.content,
        soul_context=SOUL_TEXT,
        memory_context="- [fact] Turn 3 recall",
        observer_context="Time: 14:38:10 UTC\nWindow: Terminal",
        additional_context="User: Forget Aurora",
    )
    assert assembly_after_forget.cache_prefix_digest != assembly_turn_1.cache_prefix_digest
    assert "Confidential codename Aurora" not in assembly_after_forget.instructions

    # Existing render_bounded_guardian_snapshot stays backwards compatible.
    legacy_content, legacy_hash = await render_bounded_guardian_snapshot(soul_context=SOUL_TEXT)
    assert "Ship Release 3 inference lanes" in legacy_content
    assert "Confidential codename Aurora" not in legacy_content
    assert len(legacy_hash) == 64


@pytest.mark.asyncio
async def test_strict_static_to_volatile_section_ordering_and_identity_dedupe(async_db):
    await memory_repository.create_memory(
        content="Zeta roadmap milestone.",
        summary="Zeta roadmap milestone",
        kind=MemoryKind.project,
        importance=0.9,
    )
    await memory_repository.create_memory(
        content="Alpha roadmap milestone.",
        summary="Alpha roadmap milestone",
        kind=MemoryKind.project,
        importance=0.9,
    )

    prefix = await get_cached_chat_guardian_prefix("sess-order", soul_context=SOUL_TEXT)
    # Deterministic alphabetical sort within bucket regardless of insertion order.
    assert prefix.content.index("Alpha roadmap milestone") < prefix.content.index("Zeta roadmap milestone")

    with (
        patch("src.agent.factory.skill_manager") as mock_skill_mgr,
        patch("src.agent.factory.get_model", return_value=MagicMock()),
        patch("src.agent.factory.ToolCallingAgent") as mock_agent_cls,
    ):
        mock_skill_mgr.get_active_skills.return_value = [
            Skill(
                name="planner",
                description="Plan milestones",
                instructions="Detailed instructions",
                requires_tools=[],
                user_invocable=True,
                enabled=True,
            )
        ]
        mock_agent_cls.return_value = MagicMock()

        # Populates bounded_guardian_snapshot from cached session prefix even when guardian_state is None!
        agent_1 = create_agent(
            soul_context=SOUL_TEXT,
            memory_context="- [fact] Dynamic turn memory",
            observer_context="Time: 10:00:00 UTC\nWindow: Browser",
            additional_context="User: Hello",
            guardian_state=None,
            session_id="sess-order",
        )
        instructions_1 = mock_agent_cls.call_args[1]["instructions"]
        assembly_1 = agent_1.prompt_assembly

        section_names = [section.name for section in assembly_1.sections]
        assert section_names == [
            "base_instructions",
            "active_skills",
            "bounded_guardian_snapshot",
            "user_identity",
            "relevant_memories",
            "observer_context",
            "conversation_history",
        ]

        # Every static section precedes every volatile section in the final instructions text.
        offsets = [
            instructions_1.index("You are Seraph"),
            instructions_1.index("## Available Skills"),
            instructions_1.index("--- GUARDIAN MEMORY SNAPSHOT ---"),
            instructions_1.index("--- USER IDENTITY ---"),
            instructions_1.index("--- RELEVANT MEMORIES ---"),
            instructions_1.index("--- CURRENT CONTEXT ---"),
            instructions_1.index("--- CONVERSATION HISTORY ---"),
        ]
        assert offsets == sorted(offsets)
        assert all(s.name in STATIC_PREFIX_SECTION_NAMES for s in assembly_1.sections[:4])
        assert all(s.name not in STATIC_PREFIX_SECTION_NAMES for s in assembly_1.sections[4:])

        # Soul lines already present in bounded_guardian_snapshot are NOT duplicated in user_identity,
        # while non-overlapping Values section is preserved.
        user_identity_section = next(s for s in assembly_1.sections if s.name == "user_identity")
        assert "Clarity over noise" in user_identity_section.content
        assert "Keep Seraph deterministic" not in user_identity_section.content
        assert "Builder" not in user_identity_section.content

        # Second turn with changed volatile observer_context produces identical cache_prefix_digest.
        agent_2 = create_agent(
            soul_context=SOUL_TEXT,
            memory_context="- [fact] Another turn memory",
            observer_context="Time: 11:22:33 UTC\nWindow: Terminal",
            additional_context="User: Hello\nAssistant: Hi\nUser: Next",
            guardian_state=None,
            session_id="sess-order",
        )
        assert agent_2.cache_prefix_digest == agent_1.cache_prefix_digest
        assert agent_2.prompt_assembly.static_prefix == agent_1.prompt_assembly.static_prefix


def test_user_identity_fully_omitted_when_completely_covered_by_snapshot():
    minimal_soul = "# Soul\n\n## Identity\nBuilder\n\n## Goals\n- Keep Seraph deterministic"
    snapshot = "- Identity: Builder\n- Goal memory: Keep Seraph deterministic"
    assembly = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        bounded_guardian_snapshot=snapshot,
        soul_context=minimal_soul,
    )
    assert [section.name for section in assembly.sections] == [
        "base_instructions",
        "bounded_guardian_snapshot",
    ]


def test_user_identity_dedupe_never_suppresses_substring_names():
    # Exact line/segment matching only: "Alex" must NOT be suppressed just because
    # "Alexander" appears inside the bounded snapshot.
    soul = "# Soul\n\n## Identity\nAlex"
    snapshot = "- Collaborators: Alexander"
    assembly = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        bounded_guardian_snapshot=snapshot,
        soul_context=soul,
    )
    user_identity = next((s for s in assembly.sections if s.name == "user_identity"), None)
    assert user_identity is not None
    assert "Alex" in user_identity.content


@pytest.mark.asyncio
async def test_build_guardian_state_uses_cached_prefix_dedupes_prompt_and_invalidates_on_tombstone(
    async_db,
    monkeypatch,
):
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from config.settings import settings
    from src.agent.session import SessionManager
    from src.auth.service import create_session
    from src.guardian.state import build_guardian_state
    from src.memory.snapshots import get_cached_chat_guardian_prefix_sync
    from src.observer.context import CurrentContext
    from src.security.trust_contract import AuthorityGrant

    monkeypatch.setattr(settings, "operator_auth_secret", "fixture-auth-password")
    _token, operator = await create_session()
    principal = replace(
        operator.principal,
        session_id="chat-prefix-sess",
        operator_session_id=operator.session_id,
        grants=(AuthorityGrant.MODEL_INFERENCE, AuthorityGrant.INGRESS),
    )
    sm = SessionManager()
    await sm.get_or_create("chat-prefix-sess", owner_principal_id=principal.principal_id)
    await sm.add_message("chat-prefix-sess", "user", "Summarize release progress")

    await memory_repository.create_memory(
        content="Launch Release 3 inference lanes.",
        summary="Launch Release 3 inference lanes",
        kind=MemoryKind.goal,
        importance=0.95,
    )
    ephemeral_secret = await memory_repository.create_memory(
        content="Secret project Nebula.",
        summary="Secret project Nebula",
        kind=MemoryKind.project,
        importance=0.9,
    )

    ctx_1 = CurrentContext(
        time_of_day="morning",
        day_of_week="Monday",
        is_working_hours=True,
        active_goals_summary="Launch Release 3",
        active_window="VS Code — factory.py",
        screen_context="Editing prompt assembly at 09:00",
        data_quality="good",
        observer_confidence="grounded",
    )
    ctx_2 = CurrentContext(
        time_of_day="afternoon",
        day_of_week="Monday",
        is_working_hours=True,
        active_goals_summary="Launch Release 3",
        active_window="Terminal — pytest",
        screen_context="Running stress tests at 15:45",
        data_quality="good",
        observer_confidence="grounded",
    )

    def _build_patches(ctx):
        return (
            patch("src.observer.manager.context_manager.get_context", return_value=ctx),
            patch("src.profile.service.sync_soul_file_to_profile", AsyncMock(return_value={"Identity": "Builder"})),
            patch("src.memory.hybrid_retrieval.search_with_status", return_value=([], False)),
            patch("src.audit.repository.audit_repository.list_events", return_value=[]),
            patch("src.observer.screen_repository.screen_observation_repo.get_recent_projects", return_value=[]),
            patch("src.guardian.feedback.guardian_feedback_repository.summarize_recent", return_value=""),
        )

    with (
        _build_patches(ctx_1)[0],
        _build_patches(ctx_1)[1],
        _build_patches(ctx_1)[2],
        _build_patches(ctx_1)[3],
        _build_patches(ctx_1)[4],
        _build_patches(ctx_1)[5],
    ):
        state_1 = await build_guardian_state(
            session_id="chat-prefix-sess",
            user_message="Summarize release progress",
            trust_principal=principal,
        )

    with (
        _build_patches(ctx_2)[0],
        _build_patches(ctx_2)[1],
        _build_patches(ctx_2)[2],
        _build_patches(ctx_2)[3],
        _build_patches(ctx_2)[4],
        _build_patches(ctx_2)[5],
    ):
        state_2 = await build_guardian_state(
            session_id="chat-prefix-sess",
            user_message="Any updates?",
            trust_principal=principal,
        )

    assert state_1.bounded_guardian_snapshot
    assert "Secret project Nebula" in state_1.bounded_guardian_snapshot
    assert state_1.bounded_guardian_snapshot == state_2.bounded_guardian_snapshot

    assembly_1 = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        guardian_state=state_1,
        session_id="chat-prefix-sess",
    )
    assembly_2 = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        guardian_state=state_2,
        session_id="chat-prefix-sess",
    )

    # Byte-identical static prefix & cache digest despite different volatile observer contexts!
    assert assembly_1.static_prefix == assembly_2.static_prefix
    assert assembly_1.cache_prefix_digest == assembly_2.cache_prefix_digest
    assert assembly_1.volatile_tail != assembly_2.volatile_tail

    # Zero prompt duplication: snapshot and relevant memories appear ONLY in their dedicated sections
    # (never duplicated inside GUARDIAN STATE)!
    assert assembly_1.static_prefix.count("Secret project Nebula") == 1
    guardian_section = next(s for s in assembly_1.sections if s.name == "guardian_state")
    assert "Bounded recall:" not in guardian_section.content
    assert "Relevant memories:" not in guardian_section.content
    assert state_1.bounded_guardian_snapshot not in guardian_section.content
    if state_1.memory_context:
        assert state_1.memory_context not in guardian_section.content

    # Session cache is populated before tombstone; direct mark_memory_tombstoned invalidates it IMMEDIATELY!
    persisted_session = await sm.get("chat-prefix-sess", owner_principal_id=principal.principal_id)
    assert persisted_session is not None
    created_at = getattr(persisted_session, "created_at", None)
    session_cache_key = f"chat-prefix-sess:{created_at.isoformat()}" if created_at is not None else "chat-prefix-sess"
    assert get_cached_chat_guardian_prefix_sync(session_cache_key) is not None

    await memory_repository.mark_memory_tombstoned(
        ephemeral_secret.memory_id,
        actor="operator",
        reason="operator_forget",
    )
    assert get_cached_chat_guardian_prefix_sync(session_cache_key) is None

    with (
        _build_patches(ctx_2)[0],
        _build_patches(ctx_2)[1],
        _build_patches(ctx_2)[2],
        _build_patches(ctx_2)[3],
        _build_patches(ctx_2)[4],
        _build_patches(ctx_2)[5],
    ):
        state_3 = await build_guardian_state(
            session_id="chat-prefix-sess",
            user_message="After forget",
            trust_principal=principal,
        )

    assert "Secret project Nebula" not in state_3.bounded_guardian_snapshot
    assert "Launch Release 3 inference lanes" in state_3.bounded_guardian_snapshot
    assembly_3 = assemble_prompt_sections(
        base_instructions="You are Seraph.",
        guardian_state=state_3,
        session_id="chat-prefix-sess",
    )
    assert assembly_3.cache_prefix_digest != assembly_1.cache_prefix_digest
    assert "Secret project Nebula" not in assembly_3.instructions

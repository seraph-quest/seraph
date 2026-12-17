"""Unit tests for native Coach tools in the single unified chat (#1623)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest

from src.approval.runtime import (
    reset_runtime_context,
    reset_runtime_operator,
    set_runtime_context,
    set_runtime_operator,
)
from src.auth.service import authenticate_token, bind_operator_principal
from src.coach.conversation import CoachConversationStatus
from src.db.coach_models import ensure_coach_search
from src.db.engine import get_session
from src.db.models import OperatorIdentity, OperatorSession, RuntimeCompositionState
from src.native_tools.loader import discover_tools
from src.native_tools.registry import get_tool_metadata
from src.runtime_plugins.capability_seams import SeamActivation
from src.runtime_plugins.coach_seam import coach_seam
from src.runtime_plugins.ownership import DOMAIN_PROVIDERS, legacy_composition_digest
from src.runtime_plugins.trust import COACH_DOMAIN
from src.tools import coach_tools
from src.tools.policy import filter_tools


@pytest.fixture
async def coach_tool_owners(db, monkeypatch):
    activation = SeamActivation(COACH_DOMAIN, "cordis", 2, "c" * 64, DOMAIN_PROVIDERS[COACH_DOMAIN], "boot")
    monkeypatch.setattr(coach_seam, "evaluate", lambda: None)
    monkeypatch.setattr(coach_seam, "activation", activation)
    monkeypatch.setattr(coach_seam, "_journal_attached", True)

    tokens = []
    async with get_session() as session:
        await ensure_coach_search(await session.connection())
        session.add(
            RuntimeCompositionState(
                runtime_domain=COACH_DOMAIN,
                owner_kind=activation.owner_kind,
                epoch=activation.epoch,
                composition_digest=activation.composition_digest,
                state="ready",
                provider=activation.provider,
            )
        )
        session.add(
            RuntimeCompositionState(
                runtime_domain="seraph.goals.v1",
                owner_kind="legacy",
                epoch=1,
                composition_digest=legacy_composition_digest("seraph.goals.v1"),
                state="ready",
                provider=DOMAIN_PROVIDERS["seraph.goals.v1"],
            )
        )
        for idx in range(2):
            identity = OperatorIdentity()
            session.add(identity)
            token = f"coach-native-tool-token-{idx}"
            session.add(
                OperatorSession(
                    operator_identity_id=identity.id,
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    idle_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                    absolute_expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                )
            )
            tokens.append(token)
    return tuple([await authenticate_token(token, touch=False) for token in tokens])


def _allow_own_server_coach(monkeypatch):
    async def _ok():
        return CoachConversationStatus(available=True, reason=None, privacy="own_server")

    monkeypatch.setattr("src.coach.conversation.conversation_status", _ok)


def test_coach_tools_are_discovered_and_allowed_in_all_policy_modes():
    discovered = {tool.name: tool for tool in discover_tools()}
    for name in coach_tools.COACH_TOOL_NAMES:
        assert name in discovered
        meta = get_tool_metadata(name)
        assert meta is not None
        assert set(["safe", "balanced", "full"]).issubset(set(meta["policy_modes"]))

    safe_filtered = {tool.name for tool in filter_tools(list(discovered.values()), "safe")}
    for name in coach_tools.COACH_TOOL_NAMES:
        assert name in safe_filtered


async def test_coach_tools_full_lifecycle_even_when_chat_session_differs_from_login_session(
    coach_tool_owners, monkeypatch
):
    operator, other = coach_tool_owners
    _allow_own_server_coach(monkeypatch)
    principal = bind_operator_principal(operator, "chat-thread-uuid-1")
    ctx_tokens = set_runtime_context("chat-thread-uuid-1", "high_risk", trust_principal=principal)
    op_token = set_runtime_operator(operator)
    try:
        # Pain & Issue & Win save immediately
        pain = coach_tools.coach_save_pain("Rushed a production migration without checking indexes")
        assert "Coach pain saved:" in pain
        assert "id=coach_" in pain

        issue = coach_tools.coach_save_issue("Skipping pre-flight migration checklist")
        assert "Coach issue saved:" in issue

        win = coach_tools.coach_save_win("Stopped before merging to verify schema constraints")
        assert "Coach win saved:" in win

        # Principle, Decision, Self-Image save as drafts until kept
        principle = coach_tools.coach_save_principle("when touching a schema migration", "verify indexes before running")
        assert "Coach principle draft:" in principle
        principle_id = principle.split("id=")[1].split(",")[0]

        decision = coach_tools.coach_save_decision("Cache latency drops below 40ms this week", 80)
        assert "Coach decision draft:" in decision

        self_image = coach_tools.coach_save_self_image("I am someone who pauses before irreversible changes")
        assert "Coach self_image draft:" in self_image

        # Exercise logging works
        exercise = coach_tools.coach_log_exercise("quiet_room")
        assert "Logged Coach exercise 'quiet_room'" in exercise

        # Search finds records cleanly & draft keep promotes to saved
        found_before = coach_tools.coach_search_records("migration")
        assert "Rushed a production migration" in found_before

        kept = coach_tools.coach_keep_draft(principle_id)
        assert f"Kept Coach principle: 'when touching a schema migration' (id={principle_id})" in kept

        found_principle = coach_tools.coach_search_records("schema migration", kind="principle")
        assert "saved]" in found_principle
    finally:
        reset_runtime_operator(op_token)
        reset_runtime_context(ctx_tokens)

    # Other operator is isolated and cannot see or keep first operator's records
    other_principal = bind_operator_principal(other, "chat-thread-uuid-2")
    ctx_tokens2 = set_runtime_context("chat-thread-uuid-2", "high_risk", trust_principal=other_principal)
    op_token2 = set_runtime_operator(other)
    try:
        assert coach_tools.coach_search_records("migration") == "No matching Coach records found."
        assert "was not found" in coach_tools.coach_keep_draft(principle_id)
    finally:
        reset_runtime_operator(op_token2)
        reset_runtime_context(ctx_tokens2)


async def test_coach_tools_fail_closed_outside_own_server_and_without_operator(coach_tool_owners, monkeypatch):
    operator, other = coach_tool_owners
    principal = bind_operator_principal(operator, "chat-thread-uuid-1")

    # 1. Missing operator & principal -> PermissionError
    with pytest.raises(PermissionError, match="authenticated operator"):
        coach_tools.coach_search_records("anything")

    # 2. Mismatched bound operator vs trust principal -> PermissionError
    ctx_tokens = set_runtime_context("chat-thread-uuid-1", "high_risk", trust_principal=principal)
    wrong_op_token = set_runtime_operator(other)
    try:
        with pytest.raises(PermissionError, match="identity mismatch"):
            coach_tools.coach_save_pain("test")
    finally:
        reset_runtime_operator(wrong_op_token)
        reset_runtime_context(ctx_tokens)

    # 3. Coach unavailable / NEAR attestation required -> blocked inline, nothing written
    async def _near_blocked():
        return CoachConversationStatus(available=False, reason="coach_near_attestation_required", privacy="unverified")

    monkeypatch.setattr("src.coach.conversation.conversation_status", _near_blocked)
    ctx_tokens = set_runtime_context("chat-thread-uuid-1", "high_risk", trust_principal=principal)
    op_token = set_runtime_operator(operator)
    try:
        blocked = coach_tools.coach_save_pain("Should not be saved")
        assert blocked.startswith("Blocked:")
        assert "coach_near_attestation_required" in blocked
    finally:
        reset_runtime_operator(op_token)
        reset_runtime_context(ctx_tokens)

    # Verify nothing landed in Coach journal
    _allow_own_server_coach(monkeypatch)
    ctx_tokens = set_runtime_context("chat-thread-uuid-1", "high_risk", trust_principal=principal)
    op_token = set_runtime_operator(operator)
    try:
        assert coach_tools.coach_search_records("Should not be saved") == "No matching Coach records found."
    finally:
        reset_runtime_operator(op_token)
        reset_runtime_context(ctx_tokens)

    # 4. Real WS/REST session-authenticated operator (_token_hash=None) binds live token hash and succeeds,
    # while missing/downgraded TrustPrincipal never falls back to a stale bound operator.
    from dataclasses import replace
    session_auth_op = replace(operator, _token_hash=None)
    ctx_tokens = set_runtime_context("chat-thread-uuid-3", "high_risk", trust_principal=principal)
    op_token = set_runtime_operator(session_auth_op)
    try:
        saved = coach_tools.coach_save_win("Bound session token hash works cleanly")
        assert "Coach win saved:" in saved
    finally:
        reset_runtime_operator(op_token)
        reset_runtime_context(ctx_tokens)

    stale_op_token = set_runtime_operator(operator)
    try:
        with pytest.raises(PermissionError, match="authenticated operator"):
            coach_tools.coach_search_records("Bound")
    finally:
        reset_runtime_operator(stale_op_token)

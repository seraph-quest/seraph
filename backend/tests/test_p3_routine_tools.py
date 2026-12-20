"""Deterministic tests for P3 read-only routine, source-watch, and governed-schedule tools."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.db import engine as db_engine
from src.db.models import (
    GovernedScheduleBinding,
    GovernedScheduleOccurrence,
    GuardianRoutine,
    GuardianSourceWatch,
    OperatorSession,
)
from src.native_tools.loader import reload_tools
from src.native_tools.registry import get_tool_metadata
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.policy import is_tool_allowed
from src.tools.routine_tools import governed_schedule_list, routine_list, source_watch_list

_ALL_P3_TOOLS = (
    ("routine_list", routine_list),
    ("source_watch_list", source_watch_list),
    ("governed_schedule_list", governed_schedule_list),
)


def _principal(
    principal_id: str = "operator:alice",
    session_id: str = "sess-alice",
    *,
    authenticated: bool = True,
    revoked: bool = False,
    principal_type: PrincipalType = PrincipalType.OPERATOR,
    grants: tuple[AuthorityGrant, ...] = (
        AuthorityGrant.INGRESS,
        AuthorityGrant.CAPABILITY_EXECUTE,
    ),
    operator_session_id: str | None = None,
) -> TrustPrincipal:
    return TrustPrincipal(
        principal_id=principal_id,
        principal_type=principal_type,
        authenticated=authenticated,
        revoked=revoked,
        grants=grants,
        session_id=session_id,
        operator_session_id=session_id if operator_session_id is None else operator_session_id,
    )


async def _seed_session(
    principal_id: str,
    session_id: str,
    *,
    token_hash: str,
    revoked_at: datetime | None = None,
    replaced_by_id: str | None = None,
    idle_delta: timedelta = timedelta(hours=1),
    abs_delta: timedelta = timedelta(hours=8),
) -> None:
    now = datetime.now(timezone.utc)
    async with db_engine.get_session() as db:
        db.add(
            OperatorSession(
                id=session_id,
                principal_id=principal_id,
                token_hash=token_hash,
                revoked_at=revoked_at,
                replaced_by_id=replaced_by_id,
                idle_expires_at=now + idle_delta,
                absolute_expires_at=now + abs_delta,
            )
        )


def test_p3_tools_discovered_and_safe_policy_allowed():
    discovered = {tool.name for tool in reload_tools()}
    for name, _ in _ALL_P3_TOOLS:
        assert name in discovered
        meta = get_tool_metadata(name)
        assert meta is not None
        assert meta.get("description")
        assert meta.get("execution_boundaries")
        assert is_tool_allowed(name, "safe")


@pytest.mark.parametrize("name,fn", _ALL_P3_TOOLS)
def test_p3_tools_fail_closed_without_live_operator_principal(db, name, fn):
    # Missing principal
    tokens = set_runtime_context("sess-anon", "high_risk", trust_principal=None)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Missing CAPABILITY_EXECUTE grant
    p = _principal(grants=(AuthorityGrant.INGRESS,))
    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Revoked principal
    p = _principal(revoked=True)
    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Non-operator principal
    p = _principal(principal_type=PrincipalType.SERVICE)
    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Missing operator_session_id (no fallback to session_id)
    p = _principal(operator_session_id="")
    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Empty principal.session_id fails closed
    p = TrustPrincipal(
        principal_id="operator:alice",
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        grants=(AuthorityGrant.INGRESS, AuthorityGrant.CAPABILITY_EXECUTE),
        session_id="",
        operator_session_id="sess-alice",
    )
    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Empty conversation_session fails closed
    p = _principal("operator:alice", "sess-alice")
    tokens = set_runtime_context(None, "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Unauthenticated principal fails closed
    p = _principal(authenticated=False)
    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Conversation session mismatch
    p = _principal("operator:alice", "sess-alice")
    tokens = set_runtime_context("sess-other", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_p3_tools_reject_revoked_expired_and_replaced_sessions(db):
    now = datetime.now(timezone.utc)
    await _seed_session("operator:alice-rev", "sess-rev", token_hash="t-rev", revoked_at=now - timedelta(minutes=1))
    await _seed_session("operator:alice-exp", "sess-exp", token_hash="t-exp", idle_delta=timedelta(minutes=-1))
    await _seed_session("operator:alice-abs", "sess-abs", token_hash="t-abs", abs_delta=timedelta(minutes=-1))
    await _seed_session("operator:alice-rep", "sess-rep", token_hash="t-rep", replaced_by_id="sess-next")

    for pid, sid in (
        ("operator:alice-rev", "sess-rev"),
        ("operator:alice-exp", "sess-exp"),
        ("operator:alice-abs", "sess-abs"),
        ("operator:alice-rep", "sess-rep"),
    ):
        tokens = set_runtime_context(sid, "high_risk", trust_principal=_principal(pid, sid))
        try:
            for _, fn in _ALL_P3_TOOLS:
                with pytest.raises(PermissionError, match="session"):
                    fn()
        finally:
            reset_runtime_context(tokens)

    # Tombstone session and retired local-root marker both fail closed
    async with db_engine.get_session() as db:
        db.add(
            OperatorSession(
                id="sess-tomb",
                principal_id="operator:alice-tomb",
                token_hash="t-tomb",
                is_bearer_tombstone=True,
                idle_expires_at=now + timedelta(hours=1),
                absolute_expires_at=now + timedelta(hours=8),
            )
        )
        db.add(
            OperatorSession(
                id="sess-local-stale",
                principal_id="operator:alice-local",
                token_hash="local-no-login-root",
                idle_expires_at=now + timedelta(hours=1),
                absolute_expires_at=now + timedelta(hours=8),
            )
        )
    for pid, sid in (
        ("operator:alice-tomb", "sess-tomb"),
        ("operator:alice-local", "sess-local-stale"),
    ):
        tokens = set_runtime_context(sid, "high_risk", trust_principal=_principal(pid, sid))
        try:
            for _, fn in _ALL_P3_TOOLS:
                with pytest.raises(PermissionError, match="session"):
                    fn()
        finally:
            reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_p3_tools_enforce_owner_isolation_empty_state_and_occurrence_ordering(db):
    now = datetime.now(timezone.utc)
    await _seed_session("operator:alice", "sess-alice", token_hash="t-alice")
    await _seed_session("operator:bob", "sess-bob", token_hash="t-bob")

    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=_principal("operator:alice", "sess-alice"))
    try:
        # Empty state
        assert json.loads(routine_list())["status"] == "empty"
        assert json.loads(source_watch_list())["status"] == "empty"
        assert json.loads(governed_schedule_list())["status"] == "empty"

        # Seed Alice & Bob rows
        async with db_engine.get_session() as session:
            session.add(
                GuardianRoutine(
                    id="rt-alice",
                    owner_principal_id="operator:alice",
                    owner_session_id="sess-alice",
                    name="Morning Brief",
                    state="active",
                    revision=2,
                    current_version=1,
                )
            )
            session.add(
                GuardianRoutine(
                    id="rt-bob",
                    owner_principal_id="operator:bob",
                    owner_session_id="sess-bob",
                    name="Bob Secret Routine",
                    state="active",
                )
            )
            session.add(
                GuardianSourceWatch(
                    id="sw-alice",
                    goal_id="goal-a",
                    owner_principal_id="operator:alice",
                    owner_session_id="sess-alice",
                    state="active",
                    plan_revision=3,
                    scheduled_job_id="job-sw-a",
                    criteria_json='{"secret":"TOP_SECRET_CRITERIA"}',
                    last_status="ok",
                )
            )
            session.add(
                GuardianSourceWatch(
                    id="sw-bob",
                    goal_id="goal-b",
                    owner_principal_id="operator:bob",
                    owner_session_id="sess-bob",
                    state="active",
                    scheduled_job_id="job-sw-b",
                )
            )
            session.add(
                GovernedScheduleBinding(
                    binding_id="gs-alice",
                    scheduled_job_id="job-gs-a",
                    owner_principal_id="operator:alice",
                    owner_session_id="sess-alice",
                    goal_id="goal-a",
                    input_artifact_id="art-a",
                    cadence_kind="daily",
                    timezone="Europe/Paris",
                    daily_hour=8,
                    daily_minute=30,
                    binding_revision=4,
                    expires_at=now + timedelta(days=7),
                    state="active",
                    schedule_idempotency_key="idem-a",
                )
            )
            session.add(
                GovernedScheduleBinding(
                    binding_id="gs-bob",
                    scheduled_job_id="job-gs-b",
                    owner_principal_id="operator:bob",
                    owner_session_id="sess-bob",
                    goal_id="goal-b",
                    input_artifact_id="art-b",
                    expires_at=now + timedelta(days=7),
                    state="active",
                    schedule_idempotency_key="idem-b",
                )
            )
            # Inverted UUID vs timestamp ordering for occurrence status
            session.add(
                GovernedScheduleOccurrence(
                    occurrence_id="zzzz-older-failed",
                    binding_id="gs-alice",
                    slot_utc=now - timedelta(days=1),
                    state="failed",
                    updated_at=now - timedelta(hours=12),
                )
            )
            session.add(
                GovernedScheduleOccurrence(
                    occurrence_id="0000-newer-completed",
                    binding_id="gs-alice",
                    slot_utc=now - timedelta(hours=1),
                    state="completed",
                    updated_at=now - timedelta(minutes=5),
                )
            )

        rt_raw = routine_list(limit=999)
        rt = json.loads(rt_raw)
        assert rt["status"] == "ok"
        assert rt["count"] == 1
        assert rt["routines"][0]["id"] == "rt-alice"
        assert "rt-bob" not in rt_raw

        sw_raw = source_watch_list(limit=0)
        sw = json.loads(sw_raw)
        assert sw["status"] == "ok"
        assert sw["count"] == 1
        assert sw["watches"][0]["id"] == "sw-alice"
        assert "sw-bob" not in sw_raw
        assert "TOP_SECRET_CRITERIA" not in sw_raw

        gs_raw = governed_schedule_list(limit=10)
        gs = json.loads(gs_raw)
        assert gs["status"] == "ok"
        assert gs["count"] == 1
        assert gs["bindings"][0]["binding_id"] == "gs-alice"
        assert gs["bindings"][0]["latest_occurrence_status"] == "completed"
        assert gs["bindings"][0]["cadence"]["daily_hour"] == 8
        assert "gs-bob" not in gs_raw
    finally:
        reset_runtime_context(tokens)

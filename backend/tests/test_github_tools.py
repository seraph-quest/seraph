"""Tests for native read-only GitHub chat tools."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.db.models import GitHubActivitySource, OperatorIdentity, OperatorSession
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.github_tools import github_recent_activity, github_repo_summary


def _principal(principal_id: str = "op-1", *, operator_session_id: str = "") -> TrustPrincipal:
    return TrustPrincipal(
        principal_id=principal_id,
        principal_type=PrincipalType.OPERATOR,
        grants=(AuthorityGrant.MODEL_INFERENCE,),
        operator_session_id=operator_session_id,
    )


@pytest.mark.asyncio
async def test_github_tools_return_activity_and_summary_when_connected_via_runtime_context(async_db, monkeypatch):
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    async with async_db() as db:
        db.add(OperatorIdentity(id="ident-1", kind="local", display_name="Pawel"))
        db.add(
            OperatorSession(
                id="sess-1",
                token_hash="hash-1",
                principal_id="op-1",
                operator_identity_id="ident-1",
                idle_expires_at=future,
                absolute_expires_at=future,
            )
        )
        db.add(
            GitHubActivitySource(
                id="gh-src-1",
                owner_identity_id="ident-1",
                owner_session_id="sess-1",
                enabled_principal_id="op-1",
                gh_entry_path="/usr/bin/gh",
                gh_install_prefix="/usr/bin",
                scope_json='{"repositories":["seraph-quest/seraph"]}',
                scope_digest="digest",
                acknowledged_gh_ambient_login=True,
                model_context_allowed=True,
                identity_id=123,
                identity_login="pawel",
                state="active",
            )
        )

    fake_view = {
        "status": "complete",
        "items": [
            {
                "kind": "pr",
                "repository": "seraph-quest/seraph",
                "number": 1616,
                "external_id": "pr-1616",
                "title": "Fix core companion loop",
                "occurred_at": "2026-12-17T10:00:00+00:00",
            },
            {
                "kind": "commit",
                "repository": "seraph-quest/seraph",
                "number": None,
                "external_id": "abcdef123456",
                "title": "Add github chat tools",
                "occurred_at": datetime(2026, 12, 17, 10, 5, tzinfo=timezone.utc).isoformat(),
            },
        ],
    }

    monkeypatch.setattr("src.tools.github_tools.github_seam_available", lambda: True)
    # Exercise real contextvars propagation into ThreadPoolExecutor without monkeypatching get_current_*.
    tokens = set_runtime_context(
        "conv-session-1",
        "balanced",
        trust_principal=_principal("op-1", operator_session_id="sess-1"),
    )
    try:
        with patch("src.tools.github_tools.GitHubActivityService") as svc_cls:
            svc = svc_cls.return_value
            svc.activity_for_day = AsyncMock(
                side_effect=[{"status": "not_collected", "items": []}, fake_view, fake_view]
            )
            svc.collect_day = AsyncMock(return_value={"status": "complete"})
            recent = github_recent_activity(days="bad-int", repository="seraph")
            summary = github_repo_summary(days=1)
    finally:
        reset_runtime_context(tokens)

    assert "@pawel" in recent
    assert "Fix core companion loop" in recent
    assert "seraph-quest/seraph (#1616)" in recent
    assert "abcdef1" in recent
    assert "seraph-quest/seraph: commit=1, pr=1" in summary
    requested_by = svc.collect_day.await_args.kwargs["requested_by"]
    assert requested_by.principal_id == "op-1"
    assert requested_by.session_id == "sess-1"
    assert requested_by.identity_id == "ident-1"


@pytest.mark.asyncio
async def test_github_tools_respect_model_context_opt_out_revocation_and_cross_owner_isolation(async_db, monkeypatch):
    future = datetime.now(timezone.utc) + timedelta(hours=1)
    async with async_db() as db:
        db.add(OperatorIdentity(id="ident-a", kind="local", display_name="Owner A"))
        db.add(OperatorIdentity(id="ident-b", kind="local", display_name="Owner B"))
        db.add(
            OperatorSession(
                id="sess-a",
                token_hash="hash-a",
                principal_id="op-a",
                operator_identity_id="ident-a",
                idle_expires_at=future,
                absolute_expires_at=future,
            )
        )
        db.add(
            OperatorSession(
                id="sess-b",
                token_hash="hash-b",
                principal_id="op-b",
                operator_identity_id="ident-b",
                idle_expires_at=future,
                absolute_expires_at=future,
            )
        )
        db.add(
            OperatorSession(
                id="sess-tombstone",
                token_hash="hash-t",
                principal_id="op-tomb",
                operator_identity_id="ident-a",
                idle_expires_at=future,
                absolute_expires_at=future,
                is_bearer_tombstone=True,
            )
        )
        db.add(
            GitHubActivitySource(
                id="gh-src-a",
                owner_identity_id="ident-a",
                owner_session_id="sess-a",
                enabled_principal_id="op-a",
                gh_entry_path="/usr/bin/gh",
                gh_install_prefix="/usr/bin",
                scope_json="{}",
                scope_digest="digest",
                acknowledged_gh_ambient_login=True,
                model_context_allowed=False,
                identity_id=101,
                identity_login="owner_a",
                state="active",
            )
        )

    monkeypatch.setattr("src.tools.github_tools.github_seam_available", lambda: True)
    t_a = set_runtime_context("conv-a", "balanced", trust_principal=_principal("op-a", operator_session_id="sess-a"))
    try:
        opt_out_msg = github_recent_activity(days=1)
    finally:
        reset_runtime_context(t_a)
    assert "sharing GitHub items with chat models is disabled" in opt_out_msg

    # Tombstone session cannot resolve owner A's identity.
    t_tomb = set_runtime_context(
        "conv-t",
        "balanced",
        trust_principal=_principal("op-tomb", operator_session_id="sess-tombstone"),
    )
    try:
        tomb_msg = github_recent_activity(days=1)
    finally:
        reset_runtime_context(t_tomb)
    assert "No active enrolled operator identity" in tomb_msg

    # Second owner without their own source cannot read owner A's source.
    t_b = set_runtime_context("conv-b", "balanced", trust_principal=_principal("op-b", operator_session_id="sess-b"))
    try:
        missing_msg = github_recent_activity(days=1)
    finally:
        reset_runtime_context(t_b)
    assert "not connected yet" in missing_msg

    monkeypatch.setattr("src.tools.github_tools.github_seam_available", lambda: False)
    seam_msg = github_repo_summary(days=7)
    assert "seraph.github.v1" in seam_msg

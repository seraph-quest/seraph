"""Deterministic tests for P4 read-only screen artifact and document build tools."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.auth.service import LOCAL_ROOT_TOKEN_MARKER
from src.db import engine as db_engine
from src.db.models import OperatorSession, ScreenObservation, WorkBoardInputArtifact
from src.native_tools.loader import reload_tools
from src.native_tools.registry import get_tool_metadata
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.artifact_tools import document_build_list, screen_artifact_list
from src.tools.policy import is_tool_allowed
from src.work_board.document_build_storage import CAPABILITY as DOCUMENT_BUILD_CAPABILITY, CHARGE as DOCUMENT_BUILD_CHARGE
from src.work_board.input_artifacts import _metadata_digest
from src.work_board.pipelines import root_binding

_ALL_P4_TOOLS = (
    ("screen_artifact_list", screen_artifact_list),
    ("document_build_list", document_build_list),
)


def _principal(
    principal_id: str = "operator:root:alice001",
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
    token_hash: str | None = None,
    revoked_at: datetime | None = None,
    replaced_by_id: str | None = None,
    idle_delta: timedelta = timedelta(hours=1),
    abs_delta: timedelta = timedelta(hours=8),
) -> None:
    now = datetime.now(timezone.utc)
    resolved_hash = f"hash-{session_id}" if token_hash is None else token_hash
    async with db_engine.get_session() as db:
        db.add(
            OperatorSession(
                id=session_id,
                principal_id=principal_id,
                token_hash=resolved_hash,
                revoked_at=revoked_at,
                replaced_by_id=replaced_by_id,
                idle_expires_at=now + idle_delta,
                absolute_expires_at=now + abs_delta,
            )
        )


def test_p4_tools_discovered_and_safe_policy_allowed():
    discovered = {t.name for t in reload_tools()}
    for name, _ in _ALL_P4_TOOLS:
        assert name in discovered
        meta = get_tool_metadata(name)
        assert meta is not None
        assert meta.get("description")
        assert meta.get("execution_boundaries")
        assert is_tool_allowed(name, "safe")


@pytest.mark.parametrize("name,fn", _ALL_P4_TOOLS)
def test_p4_tools_fail_closed_without_live_operator_principal(db, name, fn):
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

    # Empty operator_session_id (no fallback allowed)
    p = _principal(operator_session_id="")
    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Mismatched runtime session
    p = _principal(session_id="sess-alice")
    tokens = set_runtime_context("sess-bob", "high_risk", trust_principal=p)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("name,fn", _ALL_P4_TOOLS)
async def test_p4_tools_fail_closed_on_revoked_expired_or_invalid_marker(db, name, fn, monkeypatch):
    from src.auth import service as auth_service

    now = datetime.now(timezone.utc)
    # Invalid local root marker when local no-login mode is inactive
    monkeypatch.setattr(auth_service, "local_no_login_active", lambda: False)
    await _seed_session("operator:root:badmarker", "sess-bad-marker", token_hash=LOCAL_ROOT_TOKEN_MARKER)
    p = _principal(principal_id="operator:root:badmarker", session_id="sess-bad-marker")
    tokens = set_runtime_context("sess-bad-marker", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Revoked session
    await _seed_session("operator:root:revoked01", "sess-revoked", revoked_at=now - timedelta(minutes=1))
    p = _principal(principal_id="operator:root:revoked01", session_id="sess-revoked")
    tokens = set_runtime_context("sess-revoked", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Idle-expired session
    await _seed_session("operator:root:idleexp01", "sess-idle", idle_delta=timedelta(minutes=-5))
    p = _principal(principal_id="operator:root:idleexp01", session_id="sess-idle")
    tokens = set_runtime_context("sess-idle", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Replaced session
    await _seed_session("operator:root:replaced1", "sess-replaced", replaced_by_id="sess-new")
    p = _principal(principal_id="operator:root:replaced1", session_id="sess-replaced")
    tokens = set_runtime_context("sess-replaced", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Absolute-expired session
    await _seed_session("operator:root:absexp001", "sess-abs", abs_delta=timedelta(minutes=-5))
    p = _principal(principal_id="operator:root:absexp001", session_id="sess-abs")
    tokens = set_runtime_context("sess-abs", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)

    # Bearer tombstone session
    async with db_engine.get_session() as db:
        db.add(
            OperatorSession(
                id="sess-tombstone",
                principal_id="operator:root:tombstone",
                token_hash="hash-sess-tombstone",
                is_bearer_tombstone=True,
                idle_expires_at=now + timedelta(hours=1),
                absolute_expires_at=now + timedelta(hours=8),
            )
        )
    p = _principal(principal_id="operator:root:tombstone", session_id="sess-tombstone")
    tokens = set_runtime_context("sess-tombstone", "high_risk", trust_principal=p)
    try:
        with pytest.raises(PermissionError):
            fn()
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_screen_artifact_list_hides_filesystem_paths_and_clamps_limit(db):
    await _seed_session("operator:root:alice001", "sess-alice")
    async with db_engine.get_session() as db:
        db.add(
            ScreenObservation(
                id="obs-secret-path",
                app_name="Preview",
                window_title="Spec.png",
                activity_type="research",
                project="seraph",
                summary="Screenshot summary",
                details_json=json.dumps(
                    [
                        "capture_artifacts:"
                        + json.dumps(
                            {
                                "provider": "screenshot_folder",
                                "image_path": "/private/secret/shot.png",
                                "analysis_path": "/private/secret/shot.json",
                                "screenshot_folder": "/private/secret",
                            }
                        )
                    ]
                ),
            )
        )
        db.add(
            ScreenObservation(
                id="obs-edge",
                app_name="Code",
                window_title="main.py",
                activity_type="coding",
                details_json=json.dumps(
                    [
                        "capture_artifacts:"
                        + json.dumps({"provider": "paired_edge", "artifact_id": "edge-1"})
                    ]
                ),
            )
        )

    p = _principal()
    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=p)
    try:
        raw = screen_artifact_list(limit=10**400)  # OverflowError-safe clamp check
        # Huge int clamps cleanly to 50 without crashing
        data = json.loads(raw)
        assert data["status"] == "ok"
        assert data["count"] == 2
        rendered = json.dumps(data)
        assert "/private/secret" not in rendered
        for item in data["items"]:
            assert "image_path" not in item
            assert "analysis_path" not in item
            assert "screenshot_folder" not in item
        ids = {item["observation_id"] for item in data["items"]}
        assert ids == {"obs-secret-path", "obs-edge"}
    finally:
        reset_runtime_context(tokens)


@pytest.mark.asyncio
async def test_document_build_list_is_owner_scoped(db):
    await _seed_session("operator:root:alice001", "sess-alice")
    await _seed_session("operator:root:bob00001", "sess-bob")

    now = datetime.now(timezone.utc)

    expected_root = dict(root_binding())

    def _make_build(
        artifact_id: str,
        owner_principal: str,
        owner_session: str,
        *,
        root: dict | None = None,
        tamper_digest: bool = False,
    ) -> WorkBoardInputArtifact:
        meta = {
            "schema": "document-build.v1",
            "generation": 1,
            "phase": "staged",
            "sources": {},
            "spec_revision": 1,
            "spec_digest": "a" * 64,
            "selection_digest": "b" * 64,
            "original_deadline": (now + timedelta(hours=2)).isoformat(),
            "reason": None,
            "root": expected_root if root is None else root,
        }
        row = WorkBoardInputArtifact(
            artifact_id=artifact_id,
            owner_principal_id=owner_principal,
            owner_session_id=owner_session,
            goal_id="goal-1",
            goal_revision=1,
            capability_id=DOCUMENT_BUILD_CAPABILITY,
            capability_version="1",
            idempotency_key=f"idem-{artifact_id}",
            payload_sha256="c" * 64,
            typed_input_ref=f"work-input:{artifact_id}",
            size_bytes=128,
            state="available",
            document_metadata_json=json.dumps(meta, sort_keys=True, separators=(",", ":")),
            metadata_digest="0" * 64,
            document_reserved_bytes=DOCUMENT_BUILD_CHARGE,
            bound_task_id="task-1",
            bound_task_revision=1,
            revision=1,
            created_at=now,
            expires_at=now + timedelta(hours=2),
        )
        row.metadata_digest = "f" * 64 if tamper_digest else _metadata_digest(row)
        return row

    async with db_engine.get_session() as db:
        db.add(_make_build("build-alice", "operator:root:alice001", "sess-alice"))
        db.add(_make_build("build-wrong-root", "operator:root:alice001", "sess-alice", root={"other": "root"}))
        db.add(_make_build("build-tampered", "operator:root:alice001", "sess-alice", tamper_digest=True))
        db.add(_make_build("build-bob", "operator:root:bob00001", "sess-bob"))

    p = _principal()
    tokens = set_runtime_context("sess-alice", "high_risk", trust_principal=p)
    try:
        data = json.loads(document_build_list(limit=20))
        assert data["status"] == "ok"
        assert data["count"] == 1
        assert data["skipped_unverified"] == 2
        assert data["builds"][0]["build_id"] == "build-alice"
        assert data["builds"][0]["state"] == "staged"
        assert data["builds"][0]["no_learning"] is True
    finally:
        reset_runtime_context(tokens)

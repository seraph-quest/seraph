"""Tests for #1319: co-edited documents, macOS Seatbelt RSS watchdog, per-repo leases."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from src.api.documents import router as documents_router
from src.auth.service import AuthenticatedOperator
from config.settings import settings
from src.db.models import WorkBoardAttempt, WorkBoardTask, WorkflowRunState
from src.execution.process_isolation import (
    DOCUMENT_MEMORY_LIMIT_EXCEEDED,
    DOCUMENT_WALL_CLOCK_EXCEEDED,
    DocumentSandboxVariant,
    ProcessIsolationBlocked,
    probe_document_sandbox_posture,
    run_under_macos_seatbelt_rss_watchdog,
)
from src.security.trust_contract import PrincipalType, TrustPrincipal
from src.work_board import coedit_documents as coedit
from src.work_board.contracts import WorkBoardOwner, WorkBoardStatus
from src.work_board.repository import BoardError
from src.workflows.repo_repair_source import (
    _assert_repository_lane_available,
    canonical_repo_root_sha256,
    repository_lane_key,
)
from tests.support.clock import fake_clock  # noqa: F401


def _owner(principal_id: str = "principal-alice", session_id: str = "sess-1") -> WorkBoardOwner:
    return WorkBoardOwner(principal_id=principal_id, session_id=session_id)


def _operator(principal_id: str = "principal-alice", session_id: str = "sess-1") -> AuthenticatedOperator:
    now = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    principal = TrustPrincipal(
        principal_id=principal_id,
        principal_type=PrincipalType.OPERATOR,
        authenticated=True,
        revoked=False,
        session_id=session_id,
        operator_session_id=session_id,
    )
    return AuthenticatedOperator(
        session_id=session_id,
        principal=principal,
        idle_expires_at=now + timedelta(hours=1),
        absolute_expires_at=now + timedelta(hours=8),
    )


def _coedit_app(operator: AuthenticatedOperator | None) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def attach_operator(request: Request, call_next):
        if operator is not None:
            request.state.operator = operator
        return await call_next(request)

    app.include_router(documents_router, prefix="/api")
    return app


def _workspace(monkeypatch, tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(ws))
    return ws


# ------------------------------------------- 1. Co-edited documents (#1319)


def test_coedit_lifecycle_cas_proposals_revert_and_export(monkeypatch, tmp_path, fake_clock):
    _workspace(monkeypatch, tmp_path)
    owner = _owner("alice", "sess-a")
    rotated_owner = _owner("alice", "sess-b")
    other_owner = _owner("bob", "sess-c")

    created = coedit.create_document(
        owner,
        "Architecture Brief",
        "## Overview\n\nInitial overview.\n\n## Risks\n\nInitial risk.\n",
        goal_id="goal-1",
        task_id="task-1",
    )
    assert created.current_revision == 1
    assert created.revisions[0].author == coedit.DocumentAuthorKind.OPERATOR
    assert len(created.sections) == 2

    # Survives login/session rotation because storage is keyed by principal_id.
    listed = coedit.list_documents(rotated_owner)
    assert [item.doc_id for item in listed] == [created.doc_id]
    assert coedit.list_documents(other_owner) == []
    with pytest.raises(BoardError) as not_found:
        coedit.get_document(other_owner, created.doc_id)
    assert not_found.value.status_code == 404

    # Operator edit creates OPERATOR revision; stale CAS fails closed.
    fake_clock.advance(10)
    edited = coedit.apply_operator_edit(
        rotated_owner,
        created.doc_id,
        expected_revision=1,
        markdown_body="## Overview\n\nOperator refined overview.\n\n## Risks\n\nInitial risk.\n",
        note="Tighten overview",
    )
    assert edited.current_revision == 2
    assert edited.revisions[-1].author == coedit.DocumentAuthorKind.OPERATOR
    assert edited.revisions[-1].note == "Tighten overview"

    with pytest.raises(BoardError) as conflict:
        coedit.apply_operator_edit(
            rotated_owner,
            created.doc_id,
            expected_revision=1,
            markdown_body="stale overwrite",
        )
    assert conflict.value.code == "coedit_revision_conflict"
    assert conflict.value.status_code == 409
    assert conflict.value.extra["current_revision"] == 2
    assert conflict.value.extra["expected_revision"] == 1

    # Seraph proposal stays PENDING and NEVER overwrites operator text.
    proposed = coedit.propose_seraph_patch(
        rotated_owner,
        created.doc_id,
        expected_revision=2,
        section_heading="Risks",
        proposed_body="Add rollback contingency and canary notes.",
        rationale="Capture mitigation from design review.",
        source_ref="note:review-42",
    )
    assert proposed.current_revision == 2
    assert "Operator refined overview." in proposed.markdown_body
    assert "rollback contingency" not in proposed.markdown_body
    assert len(proposed.proposals) == 1
    proposal = proposed.proposals[0]
    assert proposal.status == coedit.DocumentProposalStatus.PENDING
    assert proposal.author == coedit.DocumentAuthorKind.SERAPH
    assert proposal.base_section_body == "Initial risk."

    # Rejecting a proposal keeps content untouched and prevents re-decision.
    rejected = coedit.decide_seraph_patch(
        rotated_owner,
        created.doc_id,
        proposal.proposal_id,
        expected_revision=2,
        accept=False,
    )
    assert rejected.current_revision == 2
    assert rejected.proposals[0].status == coedit.DocumentProposalStatus.REJECTED
    with pytest.raises(BoardError) as already_decided:
        coedit.decide_seraph_patch(
            rotated_owner,
            created.doc_id,
            proposal.proposal_id,
            expected_revision=2,
            accept=True,
        )
    assert already_decided.value.code == "coedit_proposal_already_decided"
    assert already_decided.value.status_code == 409

    # New proposal accepted applies cleanly as a SERAPH revision without clobbering siblings.
    proposed2 = coedit.propose_seraph_patch(
        rotated_owner,
        created.doc_id,
        expected_revision=2,
        section_heading="Risks",
        proposed_body="Verified mitigation plan.",
        rationale="Consensus mitigation.",
    )
    prop2_id = proposed2.proposals[-1].proposal_id
    accepted = coedit.decide_seraph_patch(
        rotated_owner,
        created.doc_id,
        prop2_id,
        expected_revision=2,
        accept=True,
    )
    assert accepted.current_revision == 3
    assert accepted.revisions[-1].author == coedit.DocumentAuthorKind.SERAPH
    assert accepted.revisions[-1].proposal_id == prop2_id
    assert "Operator refined overview." in accepted.markdown_body
    assert "Verified mitigation plan." in accepted.markdown_body
    assert accepted.proposals[-1].status == coedit.DocumentProposalStatus.ACCEPTED
    assert accepted.proposals[-1].applied_revision == 3

    # Proposal for a missing section appends cleanly.
    proposed3 = coedit.propose_seraph_patch(
        rotated_owner,
        created.doc_id,
        expected_revision=3,
        section_heading="Open Questions",
        proposed_body="Confirm retention window.",
        rationale="Track unresolved item.",
    )
    accepted3 = coedit.decide_seraph_patch(
        rotated_owner,
        created.doc_id,
        proposed3.proposals[-1].proposal_id,
        expected_revision=3,
        accept=True,
    )
    assert accepted3.current_revision == 4
    assert "## Open Questions" in accepted3.markdown_body
    assert "Confirm retention window." in accepted3.markdown_body

    # Revert appends an immutable new revision rather than deleting history.
    reverted = coedit.revert_to_revision(
        rotated_owner,
        created.doc_id,
        expected_revision=4,
        target_revision=1,
    )
    assert reverted.current_revision == 5
    assert len(reverted.revisions) == 5
    assert reverted.revisions[-1].reverted_from_revision == 1
    assert "Initial overview." in reverted.markdown_body

    # Export keeps document content intact (including horizontal rule ---) under # Title header.
    coedit.apply_operator_edit(
        rotated_owner,
        created.doc_id,
        expected_revision=5,
        markdown_body="---\n\n## Summary\n\nClean body.\n",
    )
    exported_bytes, filename = coedit.export_document_markdown(rotated_owner, created.doc_id)
    exported_text = exported_bytes.decode("utf-8")
    assert filename == "Architecture-Brief.md"
    assert exported_text == "# Architecture Brief\n\n---\n\n## Summary\n\nClean body.\n"


def test_coedit_stale_section_fenced_code_duplicate_heading_missing_root_and_dir_mode(monkeypatch, tmp_path):
    # Missing workspace root returns [] / 404 cleanly (no crash).
    missing_ws = tmp_path / "does-not-exist-workspace"
    monkeypatch.setattr(settings, "workspace_dir", str(missing_ws))
    owner = _owner("alice", "sess-1")
    assert coedit.list_documents(owner) == []
    with pytest.raises(BoardError) as missing_doc:
        coedit.get_document(owner, "doc-abcd1234")
    assert missing_doc.value.status_code == 404

    ws = _workspace(monkeypatch, tmp_path)

    # Fenced code blocks containing `# comment` lines do NOT split sections.
    fenced_md = (
        "## Implementation\n\n"
        "```python\n"
        "# not a heading\n"
        "x = 1\n"
        "```\n\n"
        "~~~bash\n"
        "# also not a heading\n"
        "echo hi\n"
        "~~~\n\n"
        "## Notes\n\nTail.\n"
    )
    doc = coedit.create_document(owner, "Code Doc", fenced_md)
    assert [s.heading for s in doc.sections] == ["Implementation", "Notes"]
    assert "# not a heading" in doc.sections[0].body
    assert "# also not a heading" in doc.sections[0].body

    # Stale-section proposal fails closed with 409 coedit_proposal_stale.
    proposed = coedit.propose_seraph_patch(
        owner,
        doc.doc_id,
        expected_revision=1,
        section_heading="Notes",
        proposed_body="Updated tail.",
        rationale="Refine notes.",
    )
    prop_id = proposed.proposals[0].proposal_id
    coedit.apply_operator_edit(
        owner,
        doc.doc_id,
        expected_revision=1,
        markdown_body=fenced_md.replace("Tail.", "Operator rewrote tail."),
    )
    with pytest.raises(BoardError) as stale:
        coedit.decide_seraph_patch(owner, doc.doc_id, prop_id, expected_revision=2, accept=True)
    assert stale.value.code == "coedit_proposal_stale"
    assert stale.value.status_code == 409

    # Duplicate heading fails closed on propose and patch.
    dup = coedit.create_document(owner, "Dup Doc", "## Alpha\n\none\n\n## Alpha\n\ntwo\n")
    with pytest.raises(BoardError) as dup_err:
        coedit.propose_seraph_patch(
            owner,
            dup.doc_id,
            expected_revision=1,
            section_heading="Alpha",
            proposed_body="ambiguous",
            rationale="Should fail",
        )
    assert dup_err.value.code == "coedit_duplicate_heading"
    assert dup_err.value.status_code == 409

    # NUL bytes rejected in note / rationale / source_ref.
    with pytest.raises(BoardError) as nul_note:
        coedit.apply_operator_edit(owner, doc.doc_id, expected_revision=2, markdown_body="ok", note="bad\x00note")
    assert nul_note.value.status_code == 422
    with pytest.raises(BoardError) as nul_rationale:
        coedit.propose_seraph_patch(
            owner, doc.doc_id, expected_revision=2, section_heading="Notes",
            proposed_body="ok", rationale="bad\x00why",
        )
    assert nul_rationale.value.status_code == 422

    # Group/world-readable coedit-documents directory fails closed.
    coedit_root = ws / "artifacts" / "coedit-documents"
    coedit_root.chmod(0o755)
    try:
        with pytest.raises(BoardError) as bad_mode:
            coedit.list_documents(owner)
        assert bad_mode.value.code == "coedit_storage_unsafe"
        assert bad_mode.value.status_code == 409
    finally:
        coedit_root.chmod(0o700)


def test_state_registry_denies_coedit_documents_and_seam_exempts_coedit_routes(tmp_path):
    from src.workspace.state_registry import (
        AgentWorkspaceAccess,
        WorkspaceConfig,
        WorkspaceIdentity,
        WorkspacePathSpec,
        WorkspaceStateClass,
        WorkspaceStateRegistry,
    )
    from src.runtime_plugins.documents import documents_seam

    registry = WorkspaceStateRegistry(
        WorkspaceConfig(
            identity=WorkspaceIdentity("synthetic-test", tmp_path),
            declared_paths=(
                WorkspacePathSpec("seraph.db", WorkspaceStateClass.CANONICAL),
                WorkspacePathSpec("artifacts", WorkspaceStateClass.CANONICAL),
            ),
        )
    )
    assert registry.agent_workspace_access("artifacts/coedit-documents") == AgentWorkspaceAccess.DENIED
    assert (
        registry.agent_workspace_access("artifacts/coedit-documents/abc/doc-1234.json")
        == AgentWorkspaceAccess.DENIED
    )
    assert documents_seam.exempt("GET", "/api/documents/coedit")
    assert documents_seam.exempt("POST", "/api/documents/coedit")
    assert documents_seam.exempt("PUT", "/api/documents/coedit/doc-1234")
    assert documents_seam.exempt("POST", "/api/documents/coedit/doc-1234/proposals")
    assert not documents_seam.exempt("POST", "/api/documents/read")


def test_coedit_rejects_symlink_storage(monkeypatch, tmp_path):
    ws = _workspace(monkeypatch, tmp_path)
    owner = _owner("alice", "sess-1")
    doc = coedit.create_document(owner, "Safe Doc", "Initial body")
    digest = hashlib.sha256(b"alice").hexdigest()
    target = tmp_path / "evil.json"
    target.write_text("{}", encoding="utf-8")
    doc_path = ws / "artifacts" / "coedit-documents" / digest / f"{doc.doc_id}.json"
    doc_path.unlink()
    os.symlink(target, doc_path)

    with pytest.raises(BoardError) as exc_info:
        coedit.get_document(owner, doc.doc_id)
    assert exc_info.value.code == "coedit_storage_unsafe"
    assert exc_info.value.status_code == 409


def test_coedit_api_routes_require_auth_and_roundtrip(monkeypatch, tmp_path):
    _workspace(monkeypatch, tmp_path)

    unauth_client = TestClient(_coedit_app(None))
    assert unauth_client.get("/api/documents/coedit").status_code == 401

    client = TestClient(_coedit_app(_operator("alice", "sess-api-1")))
    create_resp = client.post(
        "/api/documents/coedit",
        json={"title": "Spec Note", "initial_markdown": "## Scope\n\nv1\n"},
    )
    assert create_resp.status_code == 201
    assert create_resp.headers["cache-control"] == "no-store"
    doc = create_resp.json()
    doc_id = doc["doc_id"]

    list_resp = client.get("/api/documents/coedit")
    assert list_resp.status_code == 200
    assert [item["doc_id"] for item in list_resp.json()["documents"]] == [doc_id]

    edit_resp = client.put(
        f"/api/documents/coedit/{doc_id}",
        json={"expected_revision": 1, "markdown_body": "## Scope\n\nv2\n", "note": "bump"},
    )
    assert edit_resp.status_code == 200
    assert edit_resp.json()["current_revision"] == 2

    stale_resp = client.put(
        f"/api/documents/coedit/{doc_id}",
        json={"expected_revision": 1, "markdown_body": "nope"},
    )
    assert stale_resp.status_code == 409
    assert stale_resp.json()["detail"]["code"] == "coedit_revision_conflict"

    prop_resp = client.post(
        f"/api/documents/coedit/{doc_id}/proposals",
        json={
            "expected_revision": 2,
            "section_heading": "Scope",
            "proposed_body": "v3 proposed",
            "rationale": "Clarify milestone",
        },
    )
    assert prop_resp.status_code == 200
    prop_id = prop_resp.json()["proposals"][0]["proposal_id"]

    decide_resp = client.post(
        f"/api/documents/coedit/{doc_id}/proposals/{prop_id}/decide",
        json={"expected_revision": 2, "accept": True},
    )
    assert decide_resp.status_code == 200
    assert decide_resp.json()["current_revision"] == 3

    revert_resp = client.post(
        f"/api/documents/coedit/{doc_id}/revert",
        json={"expected_revision": 3, "target_revision": 1},
    )
    assert revert_resp.status_code == 200
    assert revert_resp.json()["current_revision"] == 4

    export_resp = client.get(f"/api/documents/coedit/{doc_id}/export")
    assert export_resp.status_code == 200
    assert export_resp.headers["content-type"].startswith("text/markdown")
    assert export_resp.text.startswith("# Spec Note\n\n")

    # Strict integer revision guard rejects string/bool.
    bad_rev = client.put(
        f"/api/documents/coedit/{doc_id}",
        json={"expected_revision": "4", "markdown_body": "nope"},
    )
    assert bad_rev.status_code == 422

    # Streaming body bound rejects oversized payloads with 413.
    oversized = client.post(
        f"/api/documents/coedit/{doc_id}/revert",
        json={"expected_revision": 4, "target_revision": 1, "pad": "x" * 9000},
    )
    assert oversized.status_code == 413
    assert oversized.json()["detail"]["code"] == "coedit_request_bound"


# ------------------------- 2. macOS Seatbelt RSS & wall-clock watchdog


class _FakeClock:
    def __init__(self, step: float = 0.0):
        self._now = 100.0
        self._step = step

    def monotonic(self) -> float:
        value = self._now
        self._now += self._step
        return value


class _FakeProc:
    def __init__(self, argv, *, polls_before_exit: int = 2, stdout_bytes: bytes = b"ok", returncode: int = 0):
        self.argv = argv
        self.pid = 424242
        self._polls_remaining = polls_before_exit
        self._killed = False
        self._returncode = returncode
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(stdout_bytes)
        self.stderr = io.BytesIO(b"")

    def poll(self):
        if self._killed:
            return -9
        if self._polls_remaining <= 0:
            return self._returncode
        self._polls_remaining -= 1
        return None

    def kill(self):
        self._killed = True
        self._returncode = -9

    def wait(self):
        return -9 if self._killed else self._returncode


def test_macos_document_sandbox_posture_and_fail_closed_missing_binary(monkeypatch, tmp_path):
    from src.execution import process_isolation as pi

    monkeypatch.setattr(pi.sys, "platform", "darwin")
    missing = tmp_path / "does-not-exist-sandbox-exec"
    monkeypatch.setattr(pi, "_DOCUMENT_SANDBOX_EXEC_PATH", str(missing))
    unavailable = probe_document_sandbox_posture(platform="darwin")
    assert not unavailable.available
    assert unavailable.isolation_variant == DocumentSandboxVariant.UNAVAILABLE
    assert unavailable.reason == "sandbox_exec_missing"
    assert unavailable.rlimit_as_enforced is False

    with pytest.raises(ProcessIsolationBlocked) as blocked_exc:
        run_under_macos_seatbelt_rss_watchdog(["/usr/bin/true"])
    assert "sandbox_exec_missing" in blocked_exc.value.code

    fake_exec = tmp_path / "sandbox-exec"
    fake_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_exec.chmod(0o755)
    # Symlinked binary must fail closed.
    symlink_exec = tmp_path / "sandbox-exec-link"
    symlink_exec.symlink_to(fake_exec)
    monkeypatch.setattr(pi, "_DOCUMENT_SANDBOX_EXEC_PATH", str(symlink_exec))
    symlink_posture = probe_document_sandbox_posture(platform="darwin")
    assert not symlink_posture.available
    assert symlink_posture.reason == "sandbox_exec_missing"

    monkeypatch.setattr(pi, "_DOCUMENT_SANDBOX_EXEC_PATH", str(fake_exec))
    posture = probe_document_sandbox_posture(platform="darwin")
    assert posture.available
    assert posture.isolation_variant == DocumentSandboxVariant.MACOS_SEATBELT_RSS_WATCHDOG
    assert posture.rlimit_as_enforced is False
    assert posture.network_denied is True


def test_macos_rss_watchdog_kills_on_rss_breach_wall_clock_and_reports_truthfully(monkeypatch, tmp_path):
    import signal
    from src.execution import process_isolation as pi

    fake_exec = tmp_path / "sandbox-exec"
    fake_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_exec.chmod(0o755)
    monkeypatch.setattr(pi.sys, "platform", "darwin")
    monkeypatch.setattr(pi, "_DOCUMENT_SANDBOX_EXEC_PATH", str(fake_exec))

    captured: list[_FakeProc] = []
    killed_groups: list[tuple[int, int]] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        killed_groups.append((pgid, sig))
        for proc in captured:
            if proc.pid == pgid:
                proc.kill()

    monkeypatch.setattr(pi.os, "killpg", fake_killpg)

    def make_rss_proc(argv, **_kwargs):
        proc = _FakeProc(argv, polls_before_exit=100)
        captured.append(proc)
        return proc

    rss_samples = iter([10 * 1024 * 1024, 600 * 1024 * 1024])
    result = run_under_macos_seatbelt_rss_watchdog(
        ["/usr/bin/python3", "-c", "pass"],
        max_rss_bytes=256 * 1024 * 1024,
        wall_clock_seconds=30.0,
        poll_interval_seconds=0.001,
        rss_reader=lambda _pid: next(rss_samples, 600 * 1024 * 1024),
        popen_factory=make_rss_proc,
        clock=_FakeClock(step=0.01),
    )
    assert result.killed_reason == DOCUMENT_MEMORY_LIMIT_EXCEEDED
    assert result.isolation_variant == DocumentSandboxVariant.MACOS_SEATBELT_RSS_WATCHDOG
    assert result.rlimit_as_enforced is False
    assert result.peak_rss_bytes == 600 * 1024 * 1024
    assert captured[0]._killed is True
    assert killed_groups[-1] == (captured[0].pid, signal.SIGKILL)
    assert captured[0].argv[0] == str(fake_exec)
    assert captured[0].argv[1] == "-p"

    # Wall-clock kill path driven deterministically by fake clock.
    def make_wall_proc(argv, **_kwargs):
        proc = _FakeProc(argv, polls_before_exit=100)
        captured.append(proc)
        return proc

    wall_result = run_under_macos_seatbelt_rss_watchdog(
        ["/usr/bin/python3", "-c", "pass"],
        max_rss_bytes=512 * 1024 * 1024,
        wall_clock_seconds=10.0,
        poll_interval_seconds=0.001,
        rss_reader=lambda _pid: 1024,
        popen_factory=make_wall_proc,
        clock=_FakeClock(step=12.0),
    )
    assert wall_result.killed_reason == DOCUMENT_WALL_CLOCK_EXCEEDED
    assert wall_result.isolation_variant == DocumentSandboxVariant.MACOS_SEATBELT_RSS_WATCHDOG
    assert wall_result.rlimit_as_enforced is False
    assert captured[-1]._killed is True

    # Clean exit records truthful posture without claiming RLIMIT_AS.
    clean = run_under_macos_seatbelt_rss_watchdog(
        ["/usr/bin/python3", "-c", "print('ok')"],
        max_rss_bytes=512 * 1024 * 1024,
        wall_clock_seconds=30.0,
        poll_interval_seconds=0.001,
        rss_reader=lambda _pid: 4096,
        popen_factory=lambda argv, **_kwargs: _FakeProc(argv, polls_before_exit=1, stdout_bytes=b"hello"),
        clock=_FakeClock(step=0.01),
    )
    assert clean.killed_reason is None
    assert clean.returncode == 0
    assert clean.stdout == b"hello"
    assert clean.peak_rss_bytes == 4096
    assert clean.posture_dict()["isolation_variant"] == "macos_seatbelt_rss_watchdog"
    assert clean.posture_dict()["rlimit_as_enforced"] is False


def test_macos_watchdog_rejects_allow_default_nan_clock_and_kills_pg_on_reader_exception(monkeypatch, tmp_path):
    from src.execution import process_isolation as pi

    fake_exec = tmp_path / "sandbox-exec"
    fake_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_exec.chmod(0o755)
    monkeypatch.setattr(pi.sys, "platform", "darwin")
    monkeypatch.setattr(pi, "_DOCUMENT_SANDBOX_EXEC_PATH", str(fake_exec))

    # Reject (allow default), missing (deny process-fork), nested deny forms,
    # unrestricted read/exec paths, parser differentials, and deep nesting.
    bad_profiles = [
        ("(version 1)(allow default)(deny network*)(deny process-fork)", "allow default"),
        ("(version 1)(deny default)(deny network*)", "process-fork"),
        ("(version 1)(deny default)(deny network*)(deny process-fork) ; comment", "comments"),
        ("(version 1)(deny default)(deny network*)(deny process-fork)(allow network* (remote ip))", "network"),
        ("(version 1)(deny default)(deny network*)(deny process-fork)(allow process-fork (subpath \"/bin\"))", "process-fork"),
        ("(version 1)(deny default)(deny network*)(deny process-fork)(allow file-write* (subpath \"/tmp\"))", "file-write\\*"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(import "bsd.sb")', "import"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(allow file-write-data (subpath "/tmp"))', "target rejected"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(deny file-read* (begin (allow default) (literal "/nonexistent")))', "without nested forms"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(deny file-read* (allow default))', "without nested forms"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(deny file-read* (import "bsd.sb"))', "without nested forms"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(deny network* (allow network*))', "without nested forms"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(allow file-read* (subpath "/"))', "target path rejected"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(allow process-exec (subpath "/"))', "target path rejected"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(allow file-read* (literal "/Users/victim/.ssh/id_rsa"))', "target rejected"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(allow file-read* (subpath "/usr/bin/../etc"))', "target path rejected"),
        ('(version 1)(deny\u00a0default)(deny network*)(deny process-fork)', "rejected character"),
        ('(version 1)(DENY NETWORK*)(deny default)(deny process-fork)', "rejected character"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)(allow file-read* (literal "/usr/bin/a\\b"))', "backslash"),
        ('(version 1)(deny default)(deny network*)(deny process-fork)' + ("(" * 20) + (")" * 20), "nesting depth"),
    ]
    for bad_profile, match in bad_profiles:
        with pytest.raises(ValueError, match=match):
            run_under_macos_seatbelt_rss_watchdog(
                ["/usr/bin/true"],
                profile=bad_profile,
                popen_factory=lambda argv, **_kwargs: _FakeProc(argv),
            )

    # Canonicalized SBPL is emitted from the validated AST (not raw caller whitespace).
    canon_procs: list[_FakeProc] = []
    run_under_macos_seatbelt_rss_watchdog(
        ["/usr/bin/true"],
        profile="  (version   1)\n(deny\tdefault)(deny network*)(deny process-fork) ",
        rss_reader=lambda _pid: 1024,
        popen_factory=lambda argv, **_kwargs: (canon_procs.append(_FakeProc(argv, polls_before_exit=1)) or canon_procs[-1]),
        clock=_FakeClock(step=0.01),
    )
    assert canon_procs[0].argv[2] == "(version 1)(deny default)(deny network*)(deny process-fork)"

    # Reject leading '-' executable flag, invalid max_rss_bytes, and negative/bool max_output_bytes.
    with pytest.raises(ValueError, match="must not start with '-'"):
        run_under_macos_seatbelt_rss_watchdog(
            ["-D", "foo=bar"],
            popen_factory=lambda argv, **_kwargs: _FakeProc(argv),
        )
    for bad_rss in (True, float("nan"), 0, -10):
        with pytest.raises(ValueError, match="max_rss_bytes"):
            run_under_macos_seatbelt_rss_watchdog(
                ["/usr/bin/true"],
                max_rss_bytes=bad_rss,  # type: ignore[arg-type]
                popen_factory=lambda argv, **_kwargs: _FakeProc(argv),
            )
    for bad_limit in (-1, True):
        with pytest.raises(ValueError, match="max_output_bytes"):
            run_under_macos_seatbelt_rss_watchdog(
                ["/usr/bin/true"],
                max_output_bytes=bad_limit,
                popen_factory=lambda argv, **_kwargs: _FakeProc(argv),
            )

    # Reject NaN / Inf wall_clock_seconds.
    for bad_wall in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite"):
            probe_document_sandbox_posture(platform="darwin", wall_clock_seconds=bad_wall)

    # Non-darwin host fails closed in watchdog even if pinned executable exists.
    monkeypatch.setattr(pi.sys, "platform", "linux")
    with pytest.raises(ProcessIsolationBlocked, match="macos_seatbelt_requires_darwin"):
        run_under_macos_seatbelt_rss_watchdog(["/usr/bin/true"])

    # Linux posture fails closed when libseccomp is unavailable.
    monkeypatch.setattr(pi, "_linux_rlimit_seccomp_available", lambda: (False, "libseccomp_unavailable"))
    linux_posture = probe_document_sandbox_posture(platform="linux")
    assert not linux_posture.available
    assert linux_posture.reason == "libseccomp_unavailable"

    # When rss_reader raises, killpg is called and streams are closed cleanly.
    monkeypatch.setattr(pi.sys, "platform", "darwin")
    killed_groups: list[tuple[int, int]] = []
    monkeypatch.setattr(pi.os, "killpg", lambda pgid, sig: killed_groups.append((pgid, sig)))
    proc_holder: list[_FakeProc] = []

    def boom_reader(_pid: int) -> int:
        raise RuntimeError("rss read boom")

    with pytest.raises(RuntimeError, match="rss read boom"):
        run_under_macos_seatbelt_rss_watchdog(
            ["/usr/bin/python3", "-c", "pass"],
            poll_interval_seconds=0.001,
            rss_reader=boom_reader,
            popen_factory=lambda argv, **_kwargs: (proc_holder.append(_FakeProc(argv, polls_before_exit=100)) or proc_holder[-1]),
            clock=_FakeClock(step=0.01),
        )
    assert killed_groups and killed_groups[0][0] == proc_holder[0].pid
    assert proc_holder[0].stdout.closed
    assert proc_holder[0].stderr.closed
    assert proc_holder[0].stdin.closed

    # Thread-start failure still kills process group and reaps child cleanly.
    thread_kill_groups: list[tuple[int, int]] = []
    monkeypatch.setattr(pi.os, "killpg", lambda pgid, sig: thread_kill_groups.append((pgid, sig)))
    thread_proc_holder: list[_FakeProc] = []
    orig_start = pi.threading.Thread.start
    calls = 0

    def flaky_start(self):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("thread start boom")
        return orig_start(self)

    monkeypatch.setattr(pi.threading.Thread, "start", flaky_start)
    with pytest.raises(RuntimeError, match="thread start boom"):
        run_under_macos_seatbelt_rss_watchdog(
            ["/usr/bin/python3", "-c", "pass"],
            poll_interval_seconds=0.001,
            rss_reader=lambda _pid: 1024,
            popen_factory=lambda argv, **_kwargs: (thread_proc_holder.append(_FakeProc(argv, polls_before_exit=100)) or thread_proc_holder[-1]),
            clock=_FakeClock(step=0.01),
        )
    assert thread_kill_groups and thread_kill_groups[0][0] == thread_proc_holder[0].pid
    assert thread_proc_holder[0].stdout.closed
    assert thread_proc_holder[0].stderr.closed
    assert thread_proc_holder[0].stdin.closed


# ----------------------------- 3. Per-repository repository_work leases


def test_canonical_repo_root_sha256_resolves_symlink_aliases(tmp_path):
    ws = tmp_path / "workspace"
    repo_a = ws / "repos" / "alpha"
    repo_b = ws / "repos" / "beta"
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)
    alias_a = ws / "repos" / "alpha-link"
    os.symlink(repo_a, alias_a)

    sha_a = canonical_repo_root_sha256("repos/alpha", workspace_root=ws)
    sha_alias = canonical_repo_root_sha256("repos/alpha-link", workspace_root=ws)
    sha_b = canonical_repo_root_sha256("repos/beta", workspace_root=ws)

    assert sha_a == sha_alias
    assert sha_a != sha_b
    assert repository_lane_key("alice", sha_a.upper()) == ("alice", sha_a)


async def _seed_running_repo_task(
    db,
    *,
    task_id: str,
    owner_principal_id: str,
    owner_session_id: str,
    workflow_run_id: str | None = None,
    repository_ref: str | None = None,
    repo_root_sha256: str | None = None,
    include_original_checkpoint: bool = True,
) -> None:
    now = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    async with db() as session:
        session.add(
            WorkBoardTask(
                task_id=task_id,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                goal_id="goal-1",
                goal_revision=1,
                title=f"Repair {task_id}",
                capability_id="engineering.repo-repair.v1",
                idempotency_key=f"idem-{task_id}",
                status=WorkBoardStatus.running,
                created_at=now,
                updated_at=now,
            )
        )
        await session.flush()
        if workflow_run_id is not None:
            session.add(
                WorkBoardAttempt(
                    attempt_id=f"attempt-{task_id}",
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                    fencing_token=1,
                    started_at=now,
                )
            )
            payload: dict[str, object] = {}
            if repository_ref is not None:
                payload["original_input"] = {"repository_ref": repository_ref}
            if repo_root_sha256 is not None:
                payload["repo_root_sha256"] = repo_root_sha256
            from src.workflows.job_runtime import _digest
            history = (
                [{
                    "checkpoint_id": "repository:original:v1",
                    "safe": True,
                    "state_digest": _digest(payload),
                    "payload": payload,
                }]
                if include_original_checkpoint
                else []
            )
            session.add(
                WorkflowRunState(
                    run_identity=workflow_run_id,
                    root_run_identity=workflow_run_id,
                    workflow_name="engineering.repo-repair.v1",
                    owner_kind="user",
                    owner_principal_id=owner_principal_id,
                    operator_session_id=owner_session_id,
                    session_id=None,
                    goal_id="goal-1",
                    goal_revision=1,
                    job_kind="engineering.repo-repair.v1",
                    capability_version="1",
                    service_id="repo-repair",
                    idempotency_scope="original-repository-child",
                    idempotency_key=f"child-{task_id}",
                    idempotency_binding=f"bind-{task_id}",
                    input_digest="a" * 64,
                    authority_digest="b" * 64,
                    run_fingerprint="c" * 64,
                    status="running",
                    fencing_token=1,
                    deadline_at=now + timedelta(hours=1),
                    checkpoint_receipts_json=json.dumps(history),
                    created_at=now,
                    updated_at=now,
                )
            )
        await session.commit()


@pytest.mark.asyncio
async def test_per_repo_lease_allows_distinct_repos_blocks_same_and_symlink_and_legacy(db, tmp_path):
    ws = tmp_path / "workspace"
    repo_a = ws / "repos" / "alpha"
    repo_b = ws / "repos" / "beta"
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)
    alias_a = ws / "repos" / "alpha-alias"
    os.symlink(repo_a, alias_a)

    sha_a = canonical_repo_root_sha256("repos/alpha", workspace_root=ws)
    sha_alias_a = canonical_repo_root_sha256("repos/alpha-alias", workspace_root=ws)
    sha_b = canonical_repo_root_sha256("repos/beta", workspace_root=ws)

    await _seed_running_repo_task(
        db,
        task_id="task-alpha",
        owner_principal_id="alice",
        owner_session_id="sess-1",
        workflow_run_id="run-alpha",
        repository_ref="repos/alpha",
    )

    # Distinct repo for same owner is allowed.
    await _assert_repository_lane_available(
        db_factory=db,
        workspace_owner="alice",
        workspace_root=ws,
        repo_root_sha256=sha_b,
    )

    # Different owner on same repo path is allowed.
    await _assert_repository_lane_available(
        db_factory=db,
        workspace_owner="bob",
        workspace_root=ws,
        repo_root_sha256=sha_a,
    )

    # Same repo is blocked.
    with pytest.raises(BoardError) as same_busy:
        await _assert_repository_lane_available(
            db_factory=db,
            workspace_owner="alice",
            workspace_root=ws,
            repo_root_sha256=sha_a,
        )
    assert same_busy.value.code == "repository_execution_busy"
    assert same_busy.value.status_code == 409

    # Symlink alias resolving to the same canonical root is also blocked.
    with pytest.raises(BoardError) as alias_busy:
        await _assert_repository_lane_available(
            db_factory=db,
            workspace_owner="alice",
            workspace_root=ws,
            repo_root_sha256=sha_alias_a,
        )
    assert alias_busy.value.code == "repository_execution_busy"

    # Legacy caller omitting repo key fails closed conservatively.
    with pytest.raises(BoardError) as omitted_busy:
        await _assert_repository_lane_available(db_factory=db)
    assert omitted_busy.value.code == "repository_execution_busy"

    # Legacy running row without recorded repo_root_sha256/repository_ref fails closed for everyone.
    await _seed_running_repo_task(
        db,
        task_id="task-legacy",
        owner_principal_id="alice",
        owner_session_id="sess-1",
        workflow_run_id="run-legacy",
        include_original_checkpoint=False,
    )
    with pytest.raises(BoardError) as legacy_busy:
        await _assert_repository_lane_available(
            db_factory=db,
            workspace_owner="alice",
            workspace_root=ws,
            repo_root_sha256=sha_b,
        )
    assert legacy_busy.value.code == "repository_execution_busy"


@pytest.mark.asyncio
async def test_per_repo_lease_fails_closed_on_tampered_state_digest(db, tmp_path):
    ws = tmp_path / "workspace"
    repo_a = ws / "repos" / "alpha"
    repo_b = ws / "repos" / "beta"
    repo_a.mkdir(parents=True)
    repo_b.mkdir(parents=True)
    sha_b = canonical_repo_root_sha256("repos/beta", workspace_root=ws)

    now = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
    async with db() as session:
        session.add(
            WorkBoardTask(
                task_id="task-tampered",
                owner_principal_id="alice",
                owner_session_id="sess-1",
                goal_id="goal-1",
                goal_revision=1,
                title="Tampered task",
                capability_id="engineering.repo-repair.v1",
                idempotency_key="idem-tampered",
                status=WorkBoardStatus.running,
                created_at=now,
                updated_at=now,
            )
        )
        await session.flush()
        session.add(
            WorkBoardAttempt(
                attempt_id="attempt-tampered",
                task_id="task-tampered",
                workflow_run_id="run-tampered",
                fencing_token=1,
                started_at=now,
            )
        )
        session.add(
            WorkflowRunState(
                run_identity="run-tampered",
                root_run_identity="run-tampered",
                workflow_name="engineering.repo-repair.v1",
                owner_kind="user",
                owner_principal_id="alice",
                operator_session_id="sess-1",
                session_id=None,
                goal_id="goal-1",
                goal_revision=1,
                job_kind="engineering.repo-repair.v1",
                capability_version="1",
                service_id="repo-repair",
                idempotency_scope="original-repository-child",
                idempotency_key="child-tampered",
                idempotency_binding="bind-tampered",
                input_digest="a" * 64,
                authority_digest="b" * 64,
                run_fingerprint="c" * 64,
                status="running",
                fencing_token=1,
                deadline_at=now + timedelta(hours=1),
                checkpoint_receipts_json=json.dumps([
                    {
                        "checkpoint_id": "repository:original:v1",
                        "safe": True,
                        "state_digest": "0" * 64,
                        "payload": {"original_input": {"repository_ref": "repos/alpha"}},
                    }
                ]),
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    with pytest.raises(BoardError) as tampered_busy:
        await _assert_repository_lane_available(
            db_factory=db,
            workspace_owner="alice",
            workspace_root=ws,
            repo_root_sha256=sha_b,
        )
    assert tampered_busy.value.code == "repository_execution_busy"

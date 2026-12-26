"""Offline unit tests for scripts/release_ops.py.

Zero real network, git mutation, or GitHub CLI side effects: all subprocess
execution is intercepted via monkeypatched ``release_ops.run`` and filesystem
boundary checks operate exclusively under ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_OPS_PATH = REPO_ROOT / "scripts" / "release_ops.py"


def _load_release_ops() -> ModuleType:
    module_name = f"seraph_release_ops_test_{os.getpid()}"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, RELEASE_OPS_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _completed(
    cmd: list[str],
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=cmd, returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture
def release_ops() -> ModuleType:
    return _load_release_ops()


def test_release_ops_has_shebang_and_executable_bit() -> None:
    first_line = RELEASE_OPS_PATH.read_text(encoding="utf-8").splitlines()[0]
    assert first_line == "#!/usr/bin/env python3"
    assert os.access(RELEASE_OPS_PATH, os.X_OK)


def test_validate_ref_name_rejects_refspec_injection(release_ops: ModuleType) -> None:
    for good in ("develop", "main", "feat/my-change", "chore/bump-v0-8-0", "release/v1.2.3"):
        assert release_ops._validate_ref_name(good, "branch") == good

    for bad in (
        "",
        "@",
        "--evil",
        "+HEAD:main",
        ":develop",
        "feat:main",
        "../x",
        "a..b",
        "foo.lock",
        "dir/foo.lock/bar",
        "dir/.hidden",
        "feat@{0}",
        "feat//bar",
        "/leading",
        "trailing/",
        ".leading-dot",
        "trailing-dot.",
        "bad~1",
        "bad^2",
        "bad?q",
        "bad*s",
        "bad[0]",
        "bad\\slash",
        "bad space",
        "bad\x7fdel",
        "bad\nline",
    ):
        with pytest.raises(ValueError, match="Invalid"):
            release_ops._validate_ref_name(bad, "branch")


def test_cleanup_rejects_paths_outside_agent_worktrees(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    wt_root = fake_repo / ".agent-worktrees"
    wt_root.mkdir(parents=True)
    real_wt = wt_root / "real"
    real_wt.mkdir()
    nested = real_wt / "nested"
    nested.mkdir()
    sibling = fake_repo / ".agent-worktrees-evil" / "x"
    sibling.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    symlink_escape = wt_root / "escape"
    symlink_escape.symlink_to(outside)
    intra_symlink = wt_root / "intra-link"
    intra_symlink.symlink_to(real_wt)

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(release_ops, "run", fake_run)

    for bad_path in (
        str(fake_repo),
        str(wt_root),
        str(nested),
        str(sibling),
        str(outside),
        str(symlink_escape),
        str(intra_symlink),
        ".agent-worktrees/real/nested",
        ".agent-worktrees/../outside",
        "../outside",
        "--force",
        "",
    ):
        with pytest.raises(ValueError):
            release_ops.cmd_cleanup([bad_path], delete_branches=True)

    assert calls == []

    # Symlinked .agent-worktrees root itself must be refused.
    symlinked_repo = tmp_path / "sym-repo"
    symlinked_repo.mkdir()
    (symlinked_repo / ".agent-worktrees").symlink_to(outside)
    monkeypatch.setattr(release_ops, "REPO_ROOT", symlinked_repo)
    with pytest.raises(ValueError, match="symlinked worktrees root"):
        release_ops.cmd_cleanup([".agent-worktrees/foo"], delete_branches=False)


def test_cleanup_defaults_non_forced_and_supports_force_opt_in(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    wt_a = fake_repo / ".agent-worktrees" / "wt-a"
    wt_b = fake_repo / ".agent-worktrees" / "wt-b"
    wt_fail = fake_repo / ".agent-worktrees" / "wt-fail"
    wt_a.mkdir(parents=True)
    wt_b.mkdir(parents=True)
    wt_fail.mkdir(parents=True)

    calls: list[tuple[list[str], Path | None]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = kwargs.get("cwd")
        calls.append((cmd, cwd))
        if cmd == ["git", "branch", "--show-current"]:
            if cwd == wt_a:
                return _completed(cmd, stdout="feat/a\n")
            if cwd == wt_b:
                return _completed(cmd, stdout="develop\n")
            if cwd == wt_fail:
                return _completed(cmd, stdout="should-not-delete\n", returncode=128)
            return _completed(cmd, stdout="develop\n")
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(release_ops, "run", fake_run)

    missing = fake_repo / ".agent-worktrees" / "does-not-exist"
    rc = release_ops.cmd_cleanup(
        [str(wt_a), ".agent-worktrees/wt-b", str(wt_fail), str(missing)],
        delete_branches=True,
    )
    assert rc == 0

    cmds = [c for c, _ in calls]
    assert ["git", "worktree", "remove", "--", str(wt_a.resolve())] in cmds
    assert ["git", "worktree", "remove", "--", str(wt_b.resolve())] in cmds
    assert ["git", "worktree", "remove", "--", str(wt_fail.resolve())] in cmds
    assert not any("--force" in cmd for cmd in cmds)
    assert ["git", "branch", "-d", "--", "feat/a"] in cmds
    assert ["git", "branch", "-d", "--", "develop"] not in cmds
    assert ["git", "branch", "-d", "--", "should-not-delete"] not in cmds
    assert not any(cmd[:3] == ["git", "branch", "-D"] for cmd in cmds)
    assert cmds[-2:] == [
        ["git", "fetch", "origin", "develop"],
        ["git", "merge", "--ff-only", "origin/develop"],
    ]

    calls.clear()
    rc_force = release_ops.cmd_cleanup([str(wt_a)], delete_branches=False, force=True)
    assert rc_force == 0
    assert [c for c, _ in calls][0] == ["git", "worktree", "remove", "--force", "--", str(wt_a.resolve())]


def test_merge_pr_validates_ids_and_worktree(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    wt_303 = fake_repo / ".agent-worktrees" / "pr-303"
    wt_303.mkdir(parents=True)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(release_ops, "run", fake_run)

    rc = release_ops.cmd_merge_pr(["101", "202"], mode="squash", delete_branch=True, worktree=None)
    assert rc == 0
    assert calls == [
        ["gh", "pr", "merge", "101", "--repo", release_ops.GH_REPO, "--squash", "--delete-branch"],
        ["gh", "pr", "merge", "202", "--repo", release_ops.GH_REPO, "--squash", "--delete-branch"],
        ["git", "fetch", "origin", "develop", "main", "--tags"],
    ]

    calls.clear()
    for bad_id in ("--admin", "12a", "", "12 34", "١٢٣"):
        with pytest.raises(ValueError):
            release_ops.cmd_merge_pr(["100", bad_id], mode="merge", delete_branch=False, worktree=None)
    for bad_wt in ("--force", "../outside", str(tmp_path), ""):
        with pytest.raises(ValueError):
            release_ops.cmd_merge_pr(["100"], mode="merge", delete_branch=False, worktree=bad_wt)
    with pytest.raises(ValueError):
        release_ops.cmd_merge_pr(["100", "101"], mode="squash", delete_branch=False, worktree=".agent-worktrees/pr-303")
    assert calls == []

    rc = release_ops.cmd_merge_pr(["303"], mode="merge", delete_branch=False, worktree=".agent-worktrees/pr-303")
    assert rc == 0
    assert calls == [
        ["gh", "pr", "merge", "303", "--repo", release_ops.GH_REPO, "--merge"],
        ["git", "worktree", "remove", "--", str(wt_303.resolve())],
        ["git", "fetch", "origin", "develop", "main", "--tags"],
    ]


def test_cmd_pr_create_guards_refs_protected_branches_and_checkout(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    body_file = tmp_path / "pr_body.md"
    body_file.write_text("PR body\n", encoding="utf-8")
    calls: list[list[str]] = []
    checked_out = "feat/already-committed"

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd == ["git", "branch", "--show-current"]:
            return _completed(cmd, stdout=f"{checked_out}\n")
        if cmd[:3] == ["gh", "pr", "create"]:
            return _completed(cmd, stdout="https://github.com/seraph-quest/seraph/pull/999\n")
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "run", fake_run)

    for bad_branch, bad_base in (
        ("--evil", "develop"),
        ("+HEAD:main", "develop"),
        ("feat/ok", "--base-evil"),
        ("develop", "develop"),
        ("", "develop"),
    ):
        with pytest.raises(ValueError):
            release_ops.cmd_pr_create(tmp_path, bad_branch, bad_base, None, "Title", body_file)
    with pytest.raises(ValueError, match="protected branch"):
        release_ops.cmd_pr_create(tmp_path, "develop", "main", "commit on develop", "Title", body_file)
    assert calls == []

    # Protected branch without commit_msg skips push cleanly.
    rc_rel = release_ops.cmd_pr_create(tmp_path, "develop", "main", None, "release", body_file)
    assert rc_rel == 0
    assert len(calls) == 1
    assert calls[0][:3] == ["gh", "pr", "create"]

    # Wrong branch checked out refuses before pushing.
    calls.clear()
    checked_out = "feat/other"
    with pytest.raises(RuntimeError, match="expected 'feat/already-committed'"):
        release_ops.cmd_pr_create(tmp_path, "feat/already-committed", "develop", None, "Title", body_file)
    assert calls == [["git", "branch", "--show-current"]]

    # Matching feature branch pushes explicit refs/heads/... refspec unconditionally.
    calls.clear()
    checked_out = "feat/already-committed"
    rc = release_ops.cmd_pr_create(tmp_path, "feat/already-committed", "develop", None, "Title", body_file)
    assert rc == 0
    assert calls == [
        ["git", "branch", "--show-current"],
        [
            "git", "push", "-u", "origin", "--",
            "refs/heads/feat/already-committed:refs/heads/feat/already-committed",
        ],
        [
            "gh", "pr", "create", "--repo", release_ops.GH_REPO,
            "--base", "develop", "--head", "feat/already-committed",
            "--title", "Title", "--body", "PR body\n",
        ],
    ]


def test_sync_develop_requires_develop_branch(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run_wrong_branch(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed(cmd, stdout="feat/something\n")

    monkeypatch.setattr(release_ops, "run", fake_run_wrong_branch)
    assert release_ops.cmd_sync_develop() == 1
    assert calls == [["git", "branch", "--show-current"]]

    calls.clear()

    def fake_run_develop(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd == ["git", "branch", "--show-current"]:
            return _completed(cmd, stdout="develop\n")
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "run", fake_run_develop)
    assert release_ops.cmd_sync_develop() == 0
    assert calls == [
        ["git", "branch", "--show-current"],
        ["git", "fetch", "origin", "develop"],
        ["git", "merge", "--ff-only", "origin/develop"],
    ]


def test_gh_read_is_read_only_and_rerun_failed_is_separate(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "run", fake_run)

    # rerun-failed must no longer exist on gh-read.
    with pytest.raises(ValueError):
        release_ops.cmd_gh_read("rerun-failed", target="123456")

    for action in ("issue", "checks", "failed-logs"):
        for bad_val in ("", "--help", "abc", "123;id", "١٢"):
            with pytest.raises(ValueError):
                release_ops.cmd_gh_read(action, target=bad_val)

    for bad_id in ("", "--help", "abc", "١٢"):
        with pytest.raises(ValueError):
            release_ops.cmd_gh_rerun_failed(bad_id)

    for bad_limit in (0, -5, True, False):
        with pytest.raises(ValueError):
            release_ops.cmd_gh_read("issues", state="open", limit=bad_limit)

    assert calls == []

    assert release_ops.cmd_gh_read("issues", state="closed", limit=15) == 0
    assert release_ops.cmd_gh_read("issue", target="42") == 0
    assert release_ops.cmd_gh_read("issue", target="42", comments=True) == 0
    assert release_ops.cmd_gh_read("checks", target="77") == 0
    assert release_ops.cmd_gh_read("failed-logs", target="123456") == 0
    assert release_ops.cmd_gh_rerun_failed("123456") == 0

    assert calls == [
        ["gh", "issue", "list", "--repo", release_ops.GH_REPO, "--state", "closed", "--limit", "15"],
        ["gh", "issue", "view", "42", "--repo", release_ops.GH_REPO],
        ["gh", "issue", "view", "42", "--repo", release_ops.GH_REPO, "--comments"],
        ["gh", "pr", "checks", "77", "--repo", release_ops.GH_REPO],
        ["gh", "run", "view", "123456", "--repo", release_ops.GH_REPO, "--log-failed"],
        ["gh", "run", "rerun", "123456", "--repo", release_ops.GH_REPO, "--failed"],
    ]


def test_gh_read_rejects_comments_for_non_issue_actions(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(release_ops, "run", lambda cmd, **kwargs: calls.append(cmd) or _completed(cmd))

    for action, target in (("issues", None), ("checks", "77"), ("failed-logs", "123456")):
        with pytest.raises(ValueError, match="comments is only supported for gh-read issue"):
            release_ops.cmd_gh_read(action, target=target, comments=True)

    assert calls == []


def test_redact_cmd_redacts_comment_flags(release_ops: ModuleType) -> None:
    assert (
        release_ops._redact_cmd(["gh", "issue", "close", "42", "--comment", "sensitive note"])
        == "gh issue close 42 --comment [REDACTED]"
    )
    assert (
        release_ops._redact_cmd(["gh", "issue", "close", "42", "--comment=sensitive note"])
        == "gh issue close 42 --comment=[REDACTED]"
    )


def test_issue_close_validates_id_and_comment_file(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "run", fake_run)

    comment_file = tmp_path / "close.md"
    comment_file.write_text("Verified fixed on develop.\n", encoding="utf-8")

    for bad_id in ("", "--help", "abc", "123;id", "١٢"):
        with pytest.raises(ValueError, match="Invalid issue number"):
            release_ops.cmd_issue_close(bad_id, comment_file)

    with pytest.raises(FileNotFoundError, match="comment file not found"):
        release_ops.cmd_issue_close("42", tmp_path / "missing.md")

    symlink_file = tmp_path / "link.md"
    symlink_file.symlink_to(comment_file)
    with pytest.raises(ValueError, match="symlink"):
        release_ops.cmd_issue_close("42", symlink_file)

    with pytest.raises(ValueError, match="regular file"):
        release_ops.cmd_issue_close("42", tmp_path)

    secret_file = tmp_path / ".env"
    secret_file.write_text("SECRET=value\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sensitive/secret"):
        release_ops.cmd_issue_close("42", secret_file)

    oversize_file = tmp_path / "oversize.md"
    oversize_file.write_bytes(b"x" * (release_ops.ISSUE_CLOSE_COMMENT_MAX_BYTES + 1))
    with pytest.raises(ValueError, match="exceeds"):
        release_ops.cmd_issue_close("42", oversize_file)

    empty_file = tmp_path / "empty.md"
    empty_file.write_text("   \n\t ", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        release_ops.cmd_issue_close("42", empty_file)

    assert calls == []

    assert release_ops.cmd_issue_close("42", comment_file) == 0
    assert calls == [
        [
            "gh", "issue", "close", "42",
            "--repo", release_ops.GH_REPO,
            "--comment=Verified fixed on develop.\n",
        ],
    ]


def test_parse_pr_check_summary_fail_closed(release_ops: ModuleType) -> None:
    summary = release_ops._parse_pr_check_summary(
        {
            "state": "OPEN",
            "mergeStateStatus": "BLOCKED",
            "statusCheckRollup": [
                {"name": "ok-run", "conclusion": "SUCCESS"},
                {"name": "skip-run", "conclusion": "SKIPPED"},
                {"name": "neutral-run", "conclusion": "NEUTRAL"},
                {"name": "startup-bad", "conclusion": "STARTUP_FAILURE"},
                {"name": "action-bad", "conclusion": "ACTION_REQUIRED"},
                {"name": "stale-bad", "conclusion": "STALE"},
                {"name": "weird-state", "state": "SOMETHING_UNEXPECTED"},
                {"name": "expected-status", "state": "EXPECTED"},
            ],
        }
    )
    assert summary.total == 8
    assert summary.passed == 1
    assert summary.skipped == 1
    assert summary.failed == ["startup-bad", "action-bad", "stale-bad", "weird-state"]
    assert summary.pending == ["expected-status"]


def test_wait_for_pr_ci_requires_consecutive_green_and_open_state(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        [
            {"state": "OPEN", "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"name": "fast", "conclusion": "SUCCESS"}]},
            {
                "state": "OPEN",
                "mergeStateStatus": "UNKNOWN",
                "statusCheckRollup": [
                    {"name": "fast", "conclusion": "SUCCESS"},
                    {"name": "slow", "status": "IN_PROGRESS"},
                ],
            },
            {
                "state": "OPEN",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [
                    {"name": "fast", "conclusion": "SUCCESS"},
                    {"name": "slow", "conclusion": "SUCCESS"},
                ],
            },
            {
                "state": "OPEN",
                "mergeStateStatus": "CLEAN",
                "statusCheckRollup": [
                    {"name": "fast", "conclusion": "SUCCESS"},
                    {"name": "slow", "conclusion": "SUCCESS"},
                ],
            },
        ]
    )
    poll_count = 0

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal poll_count
        poll_count += 1
        return _completed(cmd, stdout=json.dumps(next(responses)))

    monkeypatch.setattr(release_ops, "run", fake_run)
    monkeypatch.setattr(release_ops.time, "sleep", lambda _s: None)
    release_ops._wait_for_pr_ci("42", timeout_s=60, poll_interval_s=1)
    assert poll_count == 4

    monkeypatch.setattr(
        release_ops,
        "run",
        lambda cmd, **kwargs: _completed(
            cmd,
            stdout=json.dumps({"state": "CLOSED", "mergeStateStatus": "UNKNOWN", "statusCheckRollup": []}),
        ),
    )
    with pytest.raises(RuntimeError, match="no longer OPEN"):
        release_ops._wait_for_pr_ci("42", timeout_s=60, poll_interval_s=1)


def test_ship_prepare_order(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    (fake_repo / ".agent-worktrees").mkdir(parents=True)
    events: list[tuple[str, Any]] = []

    monkeypatch.setattr(release_ops, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(release_ops, "_current_branch", lambda cwd: "develop")
    monkeypatch.setattr(
        release_ops,
        "cmd_merge_pr",
        lambda prs, mode, delete_branch, worktree: events.append(("merge", prs, mode, delete_branch, worktree)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_cleanup",
        lambda wts, delete_branches, force=False: events.append(("cleanup", wts, delete_branches, force)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_sync_develop",
        lambda: events.append(("sync",)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_bump",
        lambda version, worktree: events.append(("bump", version, worktree)) or 0,
    )

    rc = release_ops.cmd_ship_prepare(
        "0.8.0",
        ".agent-worktrees/bump-v0-8-0",
        merge_prs=["11", "12"],
        cleanup_worktrees=[".agent-worktrees/old-wt"],
        delete_branches=True,
    )
    assert rc == 0
    assert events == [
        ("merge", ["11", "12"], "squash", True, None),
        ("cleanup", [".agent-worktrees/old-wt"], True, False),
        ("sync",),
        ("bump", "0.8.0", ".agent-worktrees/bump-v0-8-0"),
    ]


def test_ship_commands_reject_off_develop_before_mutation(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    bump_wt = fake_repo / ".agent-worktrees" / "bump-v0-8-0"
    bump_wt.mkdir(parents=True)
    notes_file = tmp_path / "notes.md"
    notes_file.write_text("notes\n", encoding="utf-8")
    mutated = False

    def fail_if_called(*args: Any, **kwargs: Any) -> int:
        nonlocal mutated
        mutated = True
        return 0

    monkeypatch.setattr(release_ops, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(release_ops, "_current_branch", lambda cwd: "feat/not-develop")
    monkeypatch.setattr(release_ops, "cmd_merge_pr", fail_if_called)
    monkeypatch.setattr(release_ops, "cmd_cleanup", fail_if_called)
    monkeypatch.setattr(release_ops, "cmd_sync_develop", fail_if_called)
    monkeypatch.setattr(release_ops, "cmd_bump", fail_if_called)
    monkeypatch.setattr(release_ops, "_pr_create_and_get_url", fail_if_called)

    with pytest.raises(RuntimeError, match="expected 'develop'"):
        release_ops.cmd_ship_prepare("0.8.0", str(bump_wt), merge_prs=["11"])
    with pytest.raises(RuntimeError, match="expected 'develop'"):
        release_ops.cmd_ship_finish("0.8.0", str(bump_wt), notes_file, tmp_path / "Seraph.ipa")
    assert not mutated


def test_ship_finish_happy_path(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    bump_wt = fake_repo / ".agent-worktrees" / "bump-v0-8-0"
    extra_wt = fake_repo / ".agent-worktrees" / "chore-ops"
    bump_wt.mkdir(parents=True)
    extra_wt.mkdir(parents=True)
    notes_file = tmp_path / "notes.md"
    notes_file.write_text("Release notes\n", encoding="utf-8")
    ios_out = tmp_path / "Seraph.ipa"

    events: list[tuple[str, Any]] = []
    poll_counts: dict[str, int] = {"501": 0, "502": 0}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd == ["git", "branch", "--show-current"]:
            if kwargs.get("cwd") == bump_wt:
                return _completed(cmd, stdout="chore/bump-v0-8-0\n")
            return _completed(cmd, stdout="develop\n")
        if cmd[:3] == ["gh", "pr", "create"]:
            head = cmd[cmd.index("--head") + 1]
            pr_num = "501" if head == "chore/bump-v0-8-0" else "502"
            events.append(("pr_create", head, pr_num))
            return _completed(cmd, stdout=f"https://github.com/seraph-quest/seraph/pull/{pr_num}\n")
        if cmd[:3] == ["gh", "pr", "view"]:
            pr_num = cmd[3]
            poll_counts[pr_num] += 1
            if poll_counts[pr_num] == 1:
                # First poll simulates GitHub still registering checks (total == 0).
                payload = {"state": "OPEN", "mergeStateStatus": "UNKNOWN", "statusCheckRollup": []}
            else:
                payload = {
                    "state": "OPEN",
                    "mergeStateStatus": "CLEAN",
                    "statusCheckRollup": [{"name": "ci", "conclusion": "SUCCESS"}],
                }
            events.append(("ci_poll", pr_num, poll_counts[pr_num]))
            return _completed(cmd, stdout=json.dumps(payload))
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(release_ops, "run", fake_run)
    monkeypatch.setattr(release_ops.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        release_ops,
        "cmd_merge_pr",
        lambda prs, mode, delete_branch, worktree: events.append(("merge_pr", prs)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_cleanup",
        lambda wts, delete_branches, force=False: events.append(("cleanup", [Path(w).name for w in wts], delete_branches)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_sync_develop",
        lambda: events.append(("sync",)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_build_all",
        lambda out, cert_name, relaunch=True: events.append(("build_all", out, cert_name)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_release",
        lambda pr, version, nf: events.append(("release", pr, version)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_deploy",
        lambda tag, host: events.append(("deploy", tag, host)) or 0,
    )

    rc = release_ops.cmd_ship_finish(
        "0.8.0",
        str(bump_wt),
        notes_file,
        ios_out,
        host="jupyter",
        cert_name="Seraph Local Dev",
        cleanup_worktrees=[str(extra_wt)],
        ci_timeout=60,
        poll_interval=1,
    )
    assert rc == 0
    assert events == [
        ("pr_create", "chore/bump-v0-8-0", "501"),
        ("ci_poll", "501", 1),
        ("ci_poll", "501", 2),
        ("ci_poll", "501", 3),
        ("merge_pr", ["501"]),
        ("cleanup", ["bump-v0-8-0"], False),
        ("sync",),
        ("cleanup", ["chore-ops"], False),
        ("pr_create", "develop", "502"),
        ("sync",),
        ("build_all", ios_out, "Seraph Local Dev"),
        ("ci_poll", "502", 1),
        ("ci_poll", "502", 2),
        ("ci_poll", "502", 3),
        ("release", "502", "0.8.0"),
        ("deploy", "v0.8.0", "jupyter"),
    ]


def test_ship_finish_fails_fast_on_ci_failure(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    bump_wt = fake_repo / ".agent-worktrees" / "bump-v0-8-0"
    bump_wt.mkdir(parents=True)
    notes_file = tmp_path / "notes.md"
    notes_file.write_text("Release notes\n", encoding="utf-8")
    downstream_called = False

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd == ["git", "branch", "--show-current"]:
            if kwargs.get("cwd") == fake_repo:
                return _completed(cmd, stdout="develop\n")
            return _completed(cmd, stdout="chore/bump-v0-8-0\n")
        if cmd[:3] == ["gh", "pr", "create"]:
            return _completed(cmd, stdout="https://github.com/seraph-quest/seraph/pull/601\n")
        if cmd[:3] == ["gh", "pr", "view"]:
            payload = {
                "state": "OPEN",
                "mergeStateStatus": "BLOCKED",
                "statusCheckRollup": [
                    {"name": "backend-unit", "conclusion": "FAILURE"},
                    {"name": "frontend-build", "status": "IN_PROGRESS"},
                ],
            }
            return _completed(cmd, stdout=json.dumps(payload))
        return _completed(cmd)

    def fail_if_called(*args: Any, **kwargs: Any) -> int:
        nonlocal downstream_called
        downstream_called = True
        return 0

    monkeypatch.setattr(release_ops, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(release_ops, "run", fake_run)
    monkeypatch.setattr(release_ops, "cmd_merge_pr", fail_if_called)
    monkeypatch.setattr(release_ops, "cmd_build_all", fail_if_called)
    monkeypatch.setattr(release_ops, "cmd_release", fail_if_called)
    monkeypatch.setattr(release_ops, "cmd_deploy", fail_if_called)

    with pytest.raises(RuntimeError, match="backend-unit"):
        release_ops.cmd_ship_finish(
            "0.8.0",
            str(bump_wt),
            notes_file,
            tmp_path / "Seraph.ipa",
            ci_timeout=60,
            poll_interval=1,
        )
    assert not downstream_called


def test_main_argparse_dispatch_smoke(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    dispatched: list[tuple[str, Any]] = []
    notes_file = tmp_path / "notes.md"
    notes_file.write_text("n\n", encoding="utf-8")
    ios_out = tmp_path / "Seraph.ipa"

    monkeypatch.setattr(
        release_ops,
        "cmd_gh_read",
        lambda action, state="open", limit=30, target=None, comments=False: dispatched.append(("gh-read", action, state, limit, target, comments)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_issue_close",
        lambda num, comment_file: dispatched.append(("issue-close", num, comment_file)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_gh_rerun_failed",
        lambda run_id: dispatched.append(("gh-rerun-failed", run_id)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_merge_pr",
        lambda prs, mode, delete_branch, worktree: dispatched.append(("merge-pr", prs, mode, delete_branch, worktree)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_cleanup",
        lambda wts, delete_branches, force=False: dispatched.append(("cleanup", wts, delete_branches, force)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_sync_develop",
        lambda: dispatched.append(("sync-develop",)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_ship_prepare",
        lambda version, worktree, **kw: dispatched.append(("ship-prepare", version, worktree, kw)) or 0,
    )
    monkeypatch.setattr(
        release_ops,
        "cmd_ship_finish",
        lambda version, bump_wt, nf, out, **kw: dispatched.append(("ship-finish", version, bump_wt, nf, out, kw)) or 0,
    )

    comment_file = tmp_path / "comment.md"
    comment_file.write_text("Done.\n", encoding="utf-8")

    for argv in (
        ["release_ops.py", "gh-read", "issues", "--state", "all", "--limit", "10"],
        ["release_ops.py", "gh-read", "issue", "42", "--comments"],
        ["release_ops.py", "gh-read", "checks", "88"],
        ["release_ops.py", "gh-rerun-failed", "99999"],
        ["release_ops.py", "issue-close", "42", "--comment-file", str(comment_file)],
        ["release_ops.py", "merge-pr", "10", "11", "--mode", "merge"],
        ["release_ops.py", "cleanup", "--worktrees", ".agent-worktrees/a", "--force"],
        ["release_ops.py", "sync-develop"],
        ["release_ops.py", "ship-prepare", "--version", "0.8.0", "--worktree", ".agent-worktrees/bump"],
        [
            "release_ops.py", "ship-finish", "--version", "0.8.0",
            "--bump-worktree", ".agent-worktrees/bump",
            "--notes-file", str(notes_file),
            "--ios-out", str(ios_out),
        ],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        assert release_ops.main() == 0

    assert [d[0] for d in dispatched] == [
        "gh-read",
        "gh-read",
        "gh-read",
        "gh-rerun-failed",
        "issue-close",
        "merge-pr",
        "cleanup",
        "sync-develop",
        "ship-prepare",
        "ship-finish",
    ]
    assert dispatched[0] == ("gh-read", "issues", "all", 10, None, False)
    assert dispatched[1] == ("gh-read", "issue", "open", 30, "42", True)
    assert dispatched[2] == ("gh-read", "checks", "open", 30, "88", False)
    assert dispatched[3] == ("gh-rerun-failed", "99999")
    assert dispatched[4] == ("issue-close", "42", comment_file)
    assert dispatched[6] == ("cleanup", [".agent-worktrees/a"], False, True)

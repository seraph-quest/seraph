"""Offline unit tests for scripts/release_ops.py.

Zero real network, git mutation, or GitHub CLI side effects: all subprocess
execution is intercepted via monkeypatched ``release_ops.run`` and filesystem
boundary checks operate exclusively under ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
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


def test_cleanup_rejects_paths_outside_agent_worktrees(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    wt_root = fake_repo / ".agent-worktrees"
    wt_root.mkdir(parents=True)
    sibling = fake_repo / ".agent-worktrees-evil" / "x"
    sibling.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    symlink_escape = wt_root / "escape"
    symlink_escape.symlink_to(outside)

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(release_ops, "run", fake_run)

    for bad_path in (
        str(fake_repo),
        str(wt_root),
        str(sibling),
        str(outside),
        str(symlink_escape),
        ".agent-worktrees/../outside",
        "../outside",
        "",
    ):
        with pytest.raises(ValueError):
            release_ops.cmd_cleanup([bad_path], delete_branches=True)

    assert calls == []


def test_cleanup_removes_valid_worktrees_safely_and_syncs_develop(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_repo = tmp_path / "repo"
    wt_a = fake_repo / ".agent-worktrees" / "wt-a"
    wt_b = fake_repo / ".agent-worktrees" / "wt-b"
    wt_a.mkdir(parents=True)
    wt_b.mkdir(parents=True)

    calls: list[tuple[list[str], Path | None]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwd = kwargs.get("cwd")
        calls.append((cmd, cwd))
        if cmd == ["git", "branch", "--show-current"]:
            if cwd == wt_a:
                return _completed(cmd, stdout="feat/a\n")
            if cwd == wt_b:
                return _completed(cmd, stdout="develop\n")
            return _completed(cmd, stdout="develop\n")
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(release_ops, "run", fake_run)

    missing = fake_repo / ".agent-worktrees" / "does-not-exist"
    rc = release_ops.cmd_cleanup(
        [str(wt_a), ".agent-worktrees/wt-b", str(missing)],
        delete_branches=True,
    )
    assert rc == 0

    cmds = [c for c, _ in calls]
    assert ["git", "worktree", "remove", "--force", str(wt_a.resolve())] in cmds
    assert ["git", "worktree", "remove", "--force", str(wt_b.resolve())] in cmds
    assert ["git", "branch", "-d", "feat/a"] in cmds
    # Must never force-delete branches or delete protected branches.
    assert not any(cmd[:3] == ["git", "branch", "-D"] for cmd in cmds)
    assert ["git", "branch", "-d", "develop"] not in cmds
    assert cmds[-2:] == [
        ["git", "fetch", "origin", "develop"],
        ["git", "merge", "--ff-only", "origin/develop"],
    ]


def test_merge_pr_accepts_multiple_numeric_ids(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "run", fake_run)

    rc = release_ops.cmd_merge_pr(["101", "202"], mode="squash", delete_branch=True, worktree=None)
    assert rc == 0
    assert calls == [
        ["gh", "pr", "merge", "101", "--repo", release_ops.GH_REPO, "--squash", "--delete-branch"],
        ["gh", "pr", "merge", "202", "--repo", release_ops.GH_REPO, "--squash", "--delete-branch"],
        ["git", "fetch", "origin", "develop", "main", "--tags"],
    ]


def test_merge_pr_single_with_worktree_and_rejects_invalid_ids(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "run", fake_run)

    for bad_id in ("--admin", "12a", "", "12 34", "١٢٣"):
        with pytest.raises(ValueError):
            release_ops.cmd_merge_pr(["100", bad_id], mode="merge", delete_branch=False, worktree=None)
    assert calls == []

    with pytest.raises(ValueError):
        release_ops.cmd_merge_pr(["100", "101"], mode="squash", delete_branch=False, worktree=".agent-worktrees/a")
    assert calls == []

    rc = release_ops.cmd_merge_pr(["303"], mode="merge", delete_branch=False, worktree=".agent-worktrees/pr-303")
    assert rc == 0
    assert calls == [
        ["gh", "pr", "merge", "303", "--repo", release_ops.GH_REPO, "--merge"],
        ["git", "worktree", "remove", ".agent-worktrees/pr-303"],
        ["git", "fetch", "origin", "develop", "main", "--tags"],
    ]


def test_cmd_pr_create_always_pushes_without_commit_msg_and_validates_refs(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    body_file = tmp_path / "pr_body.md"
    body_file.write_text("PR body\n", encoding="utf-8")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:3] == ["gh", "pr", "create"]:
            return _completed(cmd, stdout="https://github.com/seraph-quest/seraph/pull/999\n")
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "run", fake_run)

    for bad_branch, bad_base in (("--evil", "develop"), ("feat/ok", "--base-evil"), ("", "develop")):
        with pytest.raises(ValueError):
            release_ops.cmd_pr_create(tmp_path, bad_branch, bad_base, None, "Title", body_file)
    assert calls == []

    rc = release_ops.cmd_pr_create(tmp_path, "feat/already-committed", "develop", None, "Title", body_file)
    assert rc == 0
    assert calls[0] == ["git", "push", "-u", "origin", "feat/already-committed"]
    assert calls[1][:3] == ["gh", "pr", "create"]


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


def test_gh_read_commands_and_numeric_validation(
    release_ops: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _completed(cmd)

    monkeypatch.setattr(release_ops, "run", fake_run)

    for action in ("issue", "checks", "failed-logs", "rerun-failed"):
        for bad_val in ("", "--help", "abc", "123;id", "١٢"):
            with pytest.raises(ValueError):
                release_ops.cmd_gh_read(action, target=bad_val)

    with pytest.raises(ValueError):
        release_ops.cmd_gh_read("issues", state="open", limit=0)

    assert calls == []

    assert release_ops.cmd_gh_read("issues", state="closed", limit=15) == 0
    assert release_ops.cmd_gh_read("issue", target="42") == 0
    assert release_ops.cmd_gh_read("checks", target="77") == 0
    assert release_ops.cmd_gh_read("failed-logs", target="123456") == 0
    assert release_ops.cmd_gh_read("rerun-failed", target="123456") == 0

    assert calls == [
        ["gh", "issue", "list", "--repo", release_ops.GH_REPO, "--state", "closed", "--limit", "15"],
        ["gh", "issue", "view", "42", "--repo", release_ops.GH_REPO],
        ["gh", "pr", "checks", "77", "--repo", release_ops.GH_REPO],
        ["gh", "run", "view", "123456", "--repo", release_ops.GH_REPO, "--log-failed"],
        ["gh", "run", "rerun", "123456", "--repo", release_ops.GH_REPO, "--failed"],
    ]

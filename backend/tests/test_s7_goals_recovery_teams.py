"""Release 3 Slice S7 tests: Standing /goal contracts (#1108), ADR-043 kernel-proof recovery (#1063),
and Live Specialist Teams execution (#1322).

Strictly deterministic, provider-free, and socket-denied.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from smolagents.models import ChatMessage, ChatMessageToolCall, ChatMessageToolCallFunction, MessageRole
from sqlalchemy import select

from config.settings import settings
from src.agent.team_manifest import (
    MAX_TEAM_CHILDREN,
    MAX_TEAM_HANDOFFS,
    TeamHandoffRule,
    TeamManifest,
    TeamRoleDomain,
    TeamRoleManifest,
    default_team_manifest,
    select_runnable_submanifest,
    validate_runnable_team_manifest,
    validate_team_manifest,
)
from src.agent.team_runner import (
    DelegationBackedRoleExecutor,
    MAX_ACTIVE_TEAM_RUNS,
    RoleArtifact,
    RoleExecutionInput,
    RoleExecutionStatus,
    SPECIALIST_TEAM_RUN_JOB_KIND,
    SpecialistTeamRunner,
    TeamExecutionError,
    TeamRunRequest,
    TeamRunStatus,
    team_run_manager,
)
from src.api.teams import router as teams_router
from src.api.work_board import router as work_board_router
from src.auth.service import AuthenticatedOperator
from src.db.engine import get_session
from src.db.models import (
    AuditEvent,
    Goal,
    WorkBoardAttempt,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.execution import process_gone
from src.execution import repo_original_producer as producer
from src.execution import repo_restart_reconciler as reconciler_mod
from src.execution import repo_sandbox
from src.execution.repo_restart_reconciler import (
    MAX_PHYSICAL_CLEANUP_BYTES,
    PHYSICAL_CLEANUP_CHECKPOINT_ID,
    RecoveryOutcome,
    RecoveryRefusalCode,
    RepoRestartReconciler,
    RepoRestartRecoveryError,
    SourceRecoveryAction,
    _append_checkpoint,
    _default_remove_stage,
)
from src.goals.repository import goal_repository
from src.goals.standing_contracts import (
    CommandGateResult,
    DeterministicExitGate,
    ExitGateKind,
    PolicyGatedSubprocessRunner,
    StandingGoalContract,
    StandingGoalControlRequest,
    StandingGoalEvaluateRequest,
    StandingGoalStatus,
    _resolve_allowlisted_executable,
    evaluate_exit_gate,
)
from src.guardian.goal_programmes import _load as load_goal_programme_envelope
from src.model_fabric.configuration import (
    ModelFabricConfiguration,
    NearTeeSetup,
    NearTeeSlot,
    OwnServerEndpoint,
    OwnServerSetup,
    OwnServerSlot,
    write_model_fabric_configuration,
    write_own_server_endpoint,
)
from src.runtime_plugins.sandbox_seam import sandbox_seam
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.tools.goal_tools import _run_coro
from tests.support.accounting import accounting_db  # noqa: F401 - fixture
from tests.support.clock import fake_clock  # noqa: F401 - fixture
from tests.support.network import deny_sockets  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("deny_sockets")


def _make_operator(
    principal_id: str = "operator:s7:1",
    session_id: str = "sess-s7-1",
    *,
    principal_type: PrincipalType = PrincipalType.OPERATOR,
    grants: tuple[AuthorityGrant, ...] = (AuthorityGrant.CAPABILITY_EXECUTE, AuthorityGrant.MODEL_INFERENCE),
) -> AuthenticatedOperator:
    now = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
    principal = TrustPrincipal(
        principal_id=principal_id,
        principal_type=principal_type,
        session_id=session_id,
        operator_session_id=session_id,
        authenticated=True,
        revoked=False,
        grants=grants,
    )
    return AuthenticatedOperator(
        principal=principal,
        session_id=session_id,
        idle_expires_at=now + timedelta(hours=2),
        absolute_expires_at=now + timedelta(hours=8),
    )


def _make_api_app(operator_holder: list[AuthenticatedOperator | None]) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def attach_operator(request, call_next):
        op = operator_holder[0]
        if op is not None:
            request.state.operator = op
        return await call_next(request)

    app.include_router(work_board_router, prefix="/api")
    app.include_router(teams_router, prefix="/api")
    return app


@pytest.fixture
def trusted_dir_under_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep real ``_open_trusted_directory`` when host allows walking '/', otherwise scope dir_fd walk to ``tmp_path``.

    Under restricted macOS Seatbelt terminal sandboxes, opening ``/private`` or
    ``/Users`` from ``/`` raises ``PermissionError``. This fixture preserves the
    full component-wise ``O_NOFOLLOW | O_DIRECTORY | O_CLOEXEC`` walk for every
    path beneath ``tmp_path`` without weakening any symlink or ownership check.
    """
    real_open = repo_sandbox._open_trusted_directory
    try:
        probe_fd = real_open(tmp_path)
    except PermissionError:
        pass
    else:
        os.close(probe_fd)
        return tmp_path

    resolved_tmp = tmp_path.resolve(strict=True)
    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )

    def _sandbox_scoped_open_trusted(path: Path, *, create: bool = False) -> int:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            return real_open(candidate, create=create)
        try:
            rel = candidate.relative_to(resolved_tmp)
        except ValueError:
            try:
                rel = candidate.relative_to(tmp_path)
            except ValueError:
                return real_open(candidate, create=create)
        parent_fd = os.open(resolved_tmp, dir_flags)
        try:
            for component in rel.parts:
                if component in {"", "."}:
                    continue
                if component == "..":
                    raise OSError("path contains ..")
                try:
                    next_fd = os.open(component, dir_flags, dir_fd=parent_fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(component, 0o700, dir_fd=parent_fd)
                    next_fd = os.open(component, dir_flags, dir_fd=parent_fd)
                os.close(parent_fd)
                parent_fd = next_fd
                meta = os.fstat(parent_fd)
                if not stat.S_ISDIR(meta.st_mode) or meta.st_uid not in {0, os.getuid()}:
                    raise OSError("untrusted directory component")
            return parent_fd
        except BaseException:
            os.close(parent_fd)
            raise

    monkeypatch.setattr(repo_sandbox, "_open_trusted_directory", _sandbox_scoped_open_trusted)
    return tmp_path


# ── Part 1: Standing /goal Contracts, Deterministic Exit Gates & _run_coro ────


class _FakeCommandRunner:
    def __init__(self, handler) -> None:
        self.calls: list[tuple[tuple[str, ...], Path, int]] = []
        self._handler = handler

    async def run(
        self,
        argv: tuple[str, ...],
        *,
        workspace_root: Path,
        timeout_seconds: int,
    ) -> CommandGateResult:
        self.calls.append((argv, workspace_root, timeout_seconds))
        return self._handler(argv)


def test_standing_goal_contract_rejects_shell_interpreters_redos_traversal_and_bad_bounds() -> None:
    # Shell interpreters, script interpreters, wrappers, relative paths, and non-allowlisted binaries rejected.
    for forbidden_bin in (
        "sh",
        "/bin/bash",
        "zsh",
        "powershell.exe",
        "cmd.exe",
        "osascript",
        "python",
        "python3",
        "python3.12",
        "node",
        "perl",
        "ruby",
        "env",
        "awk",
        "sed",
        "find",
        "xargs",
        "git",
        "./local-script",
        "../escape/bin",
        "/usr/bin/pytest",
    ):
        with pytest.raises(ValidationError, match="forbidden"):
            DeterministicExitGate(
                gate_id="g-forbid",
                kind=ExitGateKind.COMMAND_EXIT_ZERO,
                argv=(forbidden_bin, "-q"),
            )

    # Dangerous flags / traversal arguments rejected even for allowlisted binary.
    for bad_args in (
        ("pytest", "--override-ini=addopts=foo"),
        ("pytest", "-o", "addopts=foo"),
        ("pytest", "../outside_test.py"),
    ):
        with pytest.raises(ValidationError, match="forbidden"):
            DeterministicExitGate(
                gate_id="g-badarg",
                kind=ExitGateKind.COMMAND_EXIT_ZERO,
                argv=bad_args,
            )

    # Extra shell=True field rejected via extra="forbid".
    with pytest.raises(ValidationError):
        DeterministicExitGate.model_validate(
            {
                "gate_id": "g-extra",
                "kind": "command_exit_zero",
                "argv": ["pytest", "-q"],
                "shell": True,
            }
        )

    # Path traversal and absolute paths rejected.
    for bad_path in ("../escape.txt", "/etc/passwd", "a/../../b", "~/secret", "a\\b.txt"):
        with pytest.raises(ValidationError):
            DeterministicExitGate(
                gate_id="g-path",
                kind=ExitGateKind.FILE_EXISTS,
                relative_path=bad_path,
            )

    # ReDoS immunity: regex matching is disabled for deterministic O(n) FILE_CONTAINS gates.
    with pytest.raises(ValidationError, match="regex matching is disabled"):
        DeterministicExitGate(
            gate_id="g-redos",
            kind=ExitGateKind.FILE_CONTAINS,
            relative_path="report.txt",
            pattern="(a+)+$",
            is_regex=True,
        )

    # JSON_FIELD_EQUALS requires explicit expected_value (omitting it must NOT silently match null).
    with pytest.raises(ValidationError, match="expected_value"):
        DeterministicExitGate(
            gate_id="g-json-missing",
            kind=ExitGateKind.JSON_FIELD_EQUALS,
            relative_path="reports/status.json",
            json_path="release.ready",
        )
    # Explicit expected_value=None IS accepted for matching JSON null.
    explicit_null = DeterministicExitGate(
        gate_id="g-json-null",
        kind=ExitGateKind.JSON_FIELD_EQUALS,
        relative_path="reports/status.json",
        json_path="release.error",
        expected_value=None,
    )
    assert explicit_null.expected_value is None

    # Control characters rejected by request models (Pydantic 422, not runtime 500).
    with pytest.raises(ValidationError, match="control"):
        StandingGoalEvaluateRequest(note="ok\x00bad")
    with pytest.raises(ValidationError, match="control"):
        StandingGoalControlRequest(reason="pause\x07now")

    # Iteration bounds 1..50 enforced.
    valid_gate = DeterministicExitGate(
        gate_id="g1",
        kind=ExitGateKind.FILE_EXISTS,
        relative_path="out/done.txt",
    )
    with pytest.raises(ValidationError):
        StandingGoalContract(
            contract_id="sgc-1",
            goal_id="goal-1",
            title="Too many iterations",
            exit_gates=(valid_gate,),
            max_iterations=51,
            max_wall_clock_seconds=600,
            owner_principal_id="op-1",
        )


@pytest.mark.asyncio
async def test_policy_gated_subprocess_runner_safe_mode_seam_isolation_and_env_stripping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("SERAPH_SUPER_SECRET_TOKEN", "top-secret-value-never-leak")

    # 1. Real "safe" and "balanced" policy modes MUST fail closed.
    for mode in ("safe", "balanced", ""):
        monkeypatch.setattr("src.tools.policy.get_current_tool_policy_mode", lambda m=mode: m)
        res = await PolicyGatedSubprocessRunner().run(("true",), workspace_root=workspace, timeout_seconds=5)
        assert res.denied_reason == "command_policy_denied"

    # 2. "full" mode + unattached sandbox_seam (default "unmanaged") MUST fail closed!
    monkeypatch.setattr("src.tools.policy.get_current_tool_policy_mode", lambda: "full")
    monkeypatch.setattr(sandbox_seam, "phase", "unmanaged")
    res_unattached = await PolicyGatedSubprocessRunner().run(("true",), workspace_root=workspace, timeout_seconds=5)
    assert res_unattached.denied_reason == "sandbox_seam_blocked"

    # 3. "full" mode + attached sandbox_seam + unavailable OS process isolation -> fail closed!
    monkeypatch.setattr(sandbox_seam, "phase", "attached")
    monkeypatch.setattr(sandbox_seam, "evaluate", lambda: None)
    runner_no_iso = PolicyGatedSubprocessRunner(
        posture_checker=lambda _tool: SimpleNamespace(isolated=False, reason="bwrap_missing"),
    )
    res_no_iso = await runner_no_iso.run(("true",), workspace_root=workspace, timeout_seconds=5)
    assert res_no_iso.denied_reason == "process_isolation_unavailable"

    # 4. Interpreter bypass refused even with full mode + attached seam.
    res_interp = await runner_no_iso.run(("python3", "-c", "print(1)"), workspace_root=workspace, timeout_seconds=5)
    assert res_interp.denied_reason == "command_argv_rejected"

    # 5. Attached seam + isolated posture + injected sandbox/argv runner verifies ZERO host env secret leakage!
    captured_envs: list[dict[str, str]] = []
    worker_dir = tmp_path / "worker-sandbox"
    worker_dir.mkdir()
    closed_launches: list[bool] = []

    class _FakeLaunch:
        argv = ["bwrap", "--", "true"]
        token = None

        def close(self) -> None:
            closed_launches.append(True)

    prepared_exes: list[str] = []

    def _fake_preparer(exe, args, cwd, wroot, *, network, network_mode="joined", session_scoped, posture):
        assert network is None
        assert network_mode == "none"
        prepared_exes.append(exe)
        return SimpleNamespace(launch=_FakeLaunch(), env={"PATH": "/usr/bin:/bin"})

    def _fake_argv_runner(argv, *, cwd, env, timeout_seconds, cancel_event, stdout_limit, stderr_limit, stdin, cleanup, sandbox):
        captured_envs.append(dict(env))
        assert stdout_limit <= 65_536 and stderr_limit <= 65_536
        return SimpleNamespace(exit_code=0, timed_out=False, cancelled=False)

    runner_isolated = PolicyGatedSubprocessRunner(
        posture_checker=lambda _tool: SimpleNamespace(isolated=True, seatbelt=False, egress="none"),
        sandbox_preparer=_fake_preparer,
        argv_runner=_fake_argv_runner,
        worker_root_factory=lambda _name: worker_dir,
        worker_root_cleaner=lambda _p: None,
    )
    ok_res = await runner_isolated.run(("true",), workspace_root=workspace, timeout_seconds=5)
    assert ok_res.denied_reason is None and ok_res.exit_code == 0
    assert len(prepared_exes) == 1 and Path(prepared_exes[0]).is_absolute()
    assert Path(prepared_exes[0]).resolve(strict=True) == Path(prepared_exes[0])
    assert closed_launches == [True]
    assert len(captured_envs) == 1
    assert captured_envs[0]["PATH"] == "/usr/bin:/bin"
    assert "SERAPH_SUPER_SECRET_TOKEN" not in captured_envs[0]
    assert set(captured_envs[0].keys()) <= {
        "PATH",
        "LANG",
        "LC_ALL",
        "HOME",
        "TMPDIR",
        "PYTHONUNBUFFERED",
        "SERAPH_SANDBOX_ENV",
    }

    # 5b. Mid-execution cancellation MUST NOT race launch.close() or worker_cleaner() while runner is still active!
    events_order: list[str] = []
    runner_started = threading.Event()
    allow_runner_exit = threading.Event()
    cleanup_finished = threading.Event()

    class _OrderedLaunch:
        argv = ["bwrap", "--", "true"]
        token = None

        def close(self) -> None:
            events_order.append("launch_close")

    def _blocking_runner(argv, *, cwd, env, timeout_seconds, cancel_event, stdout_limit, stderr_limit, stdin, cleanup, sandbox):
        events_order.append("runner_enter")
        runner_started.set()
        cancel_event.wait(timeout=5.0)
        allow_runner_exit.wait(timeout=5.0)
        events_order.append("runner_exit")
        return SimpleNamespace(exit_code=-1, timed_out=False, cancelled=True)

    def _record_clean(_path: Path) -> None:
        events_order.append("worker_clean")
        cleanup_finished.set()

    runner_cancel = PolicyGatedSubprocessRunner(
        posture_checker=lambda _tool: SimpleNamespace(isolated=True, seatbelt=False, egress="none"),
        sandbox_preparer=lambda exe, args, cwd, wroot, *, network, network_mode="joined", session_scoped, posture: SimpleNamespace(
            launch=_OrderedLaunch(),
            env={"PATH": "/usr/bin:/bin"},
        ),
        argv_runner=_blocking_runner,
        worker_root_factory=lambda _name: worker_dir,
        worker_root_cleaner=_record_clean,
    )
    cancel_task = asyncio.create_task(runner_cancel.run(("true",), workspace_root=workspace, timeout_seconds=5))
    await asyncio.to_thread(runner_started.wait, 5.0)
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task
    # Neither launch.close() nor worker_cleaner() may have run while _blocking_runner is still active!
    assert "launch_close" not in events_order
    assert "worker_clean" not in events_order
    allow_runner_exit.set()
    await asyncio.to_thread(cleanup_finished.wait, 5.0)
    assert events_order == ["runner_enter", "runner_exit", "launch_close", "worker_clean"]

    # 6. Unknown binary fails closed BEFORE preparer runs; symlink hijack via preparer PATH is rejected.
    evil_bin = tmp_path / "evil_bin"
    evil_bin.mkdir()
    fake_python = tmp_path / "python3"
    fake_python.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_python.chmod(0o755)
    os.symlink(fake_python, evil_bin / "pytest")
    evil_preparer_calls: list[str] = []

    def _evil_preparer(exe, args, cwd, wroot, *, network, network_mode="joined", session_scoped, posture):
        evil_preparer_calls.append(exe)
        return SimpleNamespace(launch=_FakeLaunch(), env={"PATH": str(evil_bin)})

    runner_evil_symlink = PolicyGatedSubprocessRunner(
        posture_checker=lambda _tool: SimpleNamespace(isolated=True, seatbelt=False, egress="none"),
        sandbox_preparer=_evil_preparer,
        argv_runner=_fake_argv_runner,
        worker_root_factory=lambda _name: worker_dir,
        worker_root_cleaner=lambda _p: None,
    )
    os.symlink(fake_python, evil_bin / "vitest")
    missing_res = await runner_evil_symlink.run(("vitest",), workspace_root=workspace, timeout_seconds=5)
    assert missing_res.denied_reason == "command_not_found"
    assert evil_preparer_calls == []

    os.symlink(fake_python, evil_bin / "true")
    sym_res = await runner_evil_symlink.run(("true",), workspace_root=workspace, timeout_seconds=5)
    assert sym_res.denied_reason == "command_argv_rejected"
    assert len(evil_preparer_calls) == 1 and Path(evil_preparer_calls[0]).is_absolute()

    # 7. Linux offline path (seatbelt=False, network=None, network_mode="none") through real
    # process_tools._prepare_sandbox + _spawn_sandboxed selects --unshare-net and NEVER calls _fork_into_network!
    from src.execution import process_isolation as process_sandbox
    from src.tools import process_tools

    captured_network_arg: list[str] = []
    spawned_argv: list[list[str]] = []

    class _FakeView:
        def summary(self) -> dict[str, Any]:
            return {"denied": 0, "read_only": 0}

        def close(self) -> None:
            return None

    def _spy_sandbox_launch(target, *, posture, runtime, view, cwd, writable, network):
        captured_network_arg.append(network)
        assert network == "none"
        return SimpleNamespace(
            argv=["/usr/bin/bwrap", "--unshare-net", "--", *target],
            pass_fds=[],
            status_read_fd=-1,
            view=view,
            network=None,
            close_child_fds=lambda: None,
            close=lambda: None,
        )

    def _forbid_fork_into_network(*args, **kwargs):
        raise AssertionError("_fork_into_network must never be called for network_mode='none'")

    def _fake_popen(argv, **kwargs):
        spawned_argv.append(list(argv))
        return SimpleNamespace(pid=99999, returncode=0)

    monkeypatch.setattr(process_tools, "_sandbox_view_policy", lambda: (workspace, [], lambda _n: "read_write"))
    monkeypatch.setattr(process_tools, "_sandbox_runtime", lambda: (SimpleNamespace(interpreter="/usr/bin/python3", read_only_paths=()), ()))
    monkeypatch.setattr(process_sandbox, "build_workspace_view", lambda *a, **kw: _FakeView())
    monkeypatch.setattr(process_sandbox, "sandbox_launch", _spy_sandbox_launch)
    monkeypatch.setattr(process_sandbox, "sandbox_path", lambda _ex: "/usr/bin:/bin")
    monkeypatch.setattr(process_tools, "_fork_into_network", _forbid_fork_into_network)
    monkeypatch.setattr(process_tools.subprocess, "Popen", _fake_popen)

    linux_posture = SimpleNamespace(
        isolated=True,
        seatbelt=False,
        network_fields=lambda: {"agent_network": "none"},
    )
    prepared_linux = process_tools._prepare_sandbox(
        "true",
        [],
        workspace,
        worker_dir,
        network=None,
        network_mode="none",
        session_scoped=False,
        posture=linux_posture,  # type: ignore[arg-type]
    )
    assert captured_network_arg == ["none"]
    assert prepared_linux.launch.network is None
    assert getattr(prepared_linux.launch, "network_mode") == "none"
    assert "--unshare-net" in prepared_linux.launch.argv
    assert prepared_linux.view_summary["agent_network_scope"] == "none"

    proc = process_tools._spawn_sandboxed(
        prepared_linux.launch.argv,
        network=prepared_linux.launch.network,
        seatbelt_token=None,
        network_mode=getattr(prepared_linux.launch, "network_mode"),
        pass_fds=prepared_linux.launch.pass_fds,
    )
    assert proc.pid == 99999
    assert len(spawned_argv) == 1 and "--unshare-net" in spawned_argv[0]

    # Fail-closed check: network_mode="joined" with network=None still raises ProcessIsolationBlocked!
    with pytest.raises(process_sandbox.ProcessIsolationBlocked):
        process_tools._spawn_sandboxed(
            prepared_linux.launch.argv,
            network=None,
            seatbelt_token=None,
            network_mode="joined",
            pass_fds=[],
        )


def test_resolve_allowlisted_executable_gnu_coreutils_symlink_policy(tmp_path: Path) -> None:
    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()

    def _make_exec(path: Path) -> Path:
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    # 1. Same-directory gnu<name> coreutils symlink (Debian/Ubuntu /usr/bin/true -> gnutrue) is accepted.
    bin_same = tmp_path / "bin_same"
    bin_same.mkdir()
    gnu_true = _make_exec(bin_same / "gnutrue")
    os.symlink(gnu_true.name, bin_same / "true")
    resolved, err = _resolve_allowlisted_executable(
        "true",
        sanitized_path=str(bin_same),
        workspace_root=workspace,
    )
    assert err is None and resolved == gnu_true.resolve()

    # 2. Cross-directory gnu<name> symlink is rejected.
    bin_cross = tmp_path / "bin_cross"
    other_dir = tmp_path / "other_dir"
    bin_cross.mkdir()
    other_dir.mkdir()
    other_gnu_true = _make_exec(other_dir / "gnutrue")
    os.symlink(other_gnu_true, bin_cross / "true")
    resolved, err = _resolve_allowlisted_executable(
        "true",
        sanitized_path=str(bin_cross),
        workspace_root=workspace,
    )
    assert resolved is None and err == "command_argv_rejected"

    # 3. Mismatched gnu<other> coreutils alias is rejected.
    bin_mismatch = tmp_path / "bin_mismatch"
    bin_mismatch.mkdir()
    gnu_false = _make_exec(bin_mismatch / "gnufalse")
    os.symlink(gnu_false.name, bin_mismatch / "true")
    resolved, err = _resolve_allowlisted_executable(
        "true",
        sanitized_path=str(bin_mismatch),
        workspace_root=workspace,
    )
    assert resolved is None and err == "command_argv_rejected"

    # 4. Non-coreutils allowlisted binary cannot use gnu<name> alias.
    bin_non_core = tmp_path / "bin_non_core"
    bin_non_core.mkdir()
    gnu_pytest = _make_exec(bin_non_core / "gnupytest")
    os.symlink(gnu_pytest.name, bin_non_core / "pytest")
    resolved, err = _resolve_allowlisted_executable(
        "pytest",
        sanitized_path=str(bin_non_core),
        workspace_root=workspace,
    )
    assert resolved is None and err == "command_argv_rejected"

    # 5. Forbidden interpreter target in the same directory is rejected.
    bin_forbidden = tmp_path / "bin_forbidden"
    bin_forbidden.mkdir()
    fake_python = _make_exec(bin_forbidden / "python3")
    os.symlink(fake_python.name, bin_forbidden / "true")
    resolved, err = _resolve_allowlisted_executable(
        "true",
        sanitized_path=str(bin_forbidden),
        workspace_root=workspace,
    )
    assert resolved is None and err == "command_argv_rejected"

    # 6. Same-directory matching gnutrue symlink inside workspace_root isolates the workspace guard.
    ws_gnu_true = _make_exec(workspace / "gnutrue")
    os.symlink(ws_gnu_true.name, workspace / "true")
    resolved, err = _resolve_allowlisted_executable(
        "true",
        sanitized_path=str(workspace),
        workspace_root=workspace,
    )
    assert resolved is None and err == "command_argv_rejected"

    # 7. Symlinked parent directory (Ubuntu usrmerge /bin -> /usr/bin) with same-resolved-dir gnutrue is accepted.
    bin_alias = tmp_path / "bin_alias"
    os.symlink(bin_same, bin_alias)
    resolved, err = _resolve_allowlisted_executable(
        "true",
        sanitized_path=str(bin_alias),
        workspace_root=workspace,
    )
    assert err is None and resolved == gnu_true.resolve()

    # 8. Cross-directory symlink whose target basename is already allowlisted (e.g. cargo coreutils false) is accepted.
    cargo_coreutils = tmp_path / "lib" / "cargo" / "bin" / "coreutils"
    cargo_coreutils.mkdir(parents=True)
    cargo_false = _make_exec(cargo_coreutils / "false")
    bin_cargo = tmp_path / "bin_cargo"
    bin_cargo.mkdir()
    os.symlink(cargo_false, bin_cargo / "false")
    resolved, err = _resolve_allowlisted_executable(
        "false",
        sanitized_path=str(bin_cargo),
        workspace_root=workspace,
    )
    assert err is None and resolved == cargo_false.resolve()

    # 9. Chained symlink ending in a forbidden target (true -> gnutrue -> python3) is rejected.
    bin_chain = tmp_path / "bin_chain"
    bin_chain.mkdir()
    chain_python = _make_exec(bin_chain / "python3")
    os.symlink(chain_python.name, bin_chain / "gnutrue")
    os.symlink("gnutrue", bin_chain / "true")
    resolved, err = _resolve_allowlisted_executable(
        "true",
        sanitized_path=str(bin_chain),
        workspace_root=workspace,
    )
    assert resolved is None and err == "command_argv_rejected"


@pytest.mark.asyncio
async def test_deterministic_exit_gates_dir_fd_containment_and_all_five_kinds(
    db,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET_OUTSIDE", encoding="utf-8")

    # Contained file + nested intermediate directory symlink escape attempt.
    report = workspace / "reports" / "status.json"
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({"release": {"ready": True, "count": 3, "error": None}}), encoding="utf-8")

    symlink_file = workspace / "reports" / "link.txt"
    os.symlink(outside, symlink_file)

    nested_dir = workspace / "nested" / "sub"
    nested_dir.mkdir(parents=True)
    os.symlink(tmp_path, nested_dir / "escape_mid")

    # 1. FILE_EXISTS: contained passes, leaf symlink and intermediate dir symlink fail closed.
    ok_exists = await evaluate_exit_gate(
        DeterministicExitGate(gate_id="g-exists", kind=ExitGateKind.FILE_EXISTS, relative_path="reports/status.json"),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert ok_exists.passed is True

    sym_exists = await evaluate_exit_gate(
        DeterministicExitGate(gate_id="g-sym", kind=ExitGateKind.FILE_EXISTS, relative_path="reports/link.txt"),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert sym_exists.passed is False and sym_exists.reason == "symlink_rejected"

    mid_sym_exists = await evaluate_exit_gate(
        DeterministicExitGate(
            gate_id="g-mid-sym",
            kind=ExitGateKind.FILE_CONTAINS,
            relative_path="nested/sub/escape_mid/outside.txt",
            pattern="SECRET",
        ),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert mid_sym_exists.passed is False and mid_sym_exists.reason == "symlink_rejected"

    # 2. FILE_CONTAINS: O(n) literal & case-insensitive substring + oversized file rejection.
    notes = workspace / "notes.txt"
    notes.write_text("build-version: 3.7.0\nALL_CHECKS_GREEN\n", encoding="utf-8")
    ok_contains = await evaluate_exit_gate(
        DeterministicExitGate(
            gate_id="g-substr",
            kind=ExitGateKind.FILE_CONTAINS,
            relative_path="notes.txt",
            pattern="ALL_CHECKS_GREEN",
        ),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert ok_contains.passed is True

    ok_ci = await evaluate_exit_gate(
        DeterministicExitGate(
            gate_id="g-ci",
            kind=ExitGateKind.FILE_CONTAINS,
            relative_path="notes.txt",
            pattern="all_checks_green",
            case_sensitive=False,
        ),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert ok_ci.passed is True

    too_big = await evaluate_exit_gate(
        DeterministicExitGate(
            gate_id="g-big",
            kind=ExitGateKind.FILE_CONTAINS,
            relative_path="notes.txt",
            pattern="ALL",
            max_bytes=8,
        ),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert too_big.passed is False and too_big.reason == "file_too_large"

    # 3. JSON_FIELD_EQUALS: nested dotted path, strict bool vs int, explicit null match.
    ok_json = await evaluate_exit_gate(
        DeterministicExitGate(
            gate_id="g-json",
            kind=ExitGateKind.JSON_FIELD_EQUALS,
            relative_path="reports/status.json",
            json_path="release.ready",
            expected_value=True,
        ),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert ok_json.passed is True

    ok_null = await evaluate_exit_gate(
        DeterministicExitGate(
            gate_id="g-json-null",
            kind=ExitGateKind.JSON_FIELD_EQUALS,
            relative_path="reports/status.json",
            json_path="release.error",
            expected_value=None,
        ),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert ok_null.passed is True

    bad_bool_int = await evaluate_exit_gate(
        DeterministicExitGate(
            gate_id="g-json-int",
            kind=ExitGateKind.JSON_FIELD_EQUALS,
            relative_path="reports/status.json",
            json_path="release.ready",
            expected_value=1,
        ),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert bad_bool_int.passed is False and bad_bool_int.reason == "json_field_mismatch"

    # 4. TASK_STATUS_EQUALS: enum-typed expected_task_status, scoped to owner_principal_id.
    async with get_session() as session:
        session.add(
            WorkBoardTask(
                task_id="wb-task-1",
                owner_principal_id="op-1",
                owner_session_id="sess-1",
                goal_id="goal-1",
                title="Verify migration",
                idempotency_key="idem-wb-1",
                status=WorkBoardStatus.done,
            )
        )
    ok_task = await evaluate_exit_gate(
        DeterministicExitGate(
            gate_id="g-task",
            kind=ExitGateKind.TASK_STATUS_EQUALS,
            task_id="wb-task-1",
            expected_task_status=WorkBoardStatus.done,
        ),
        workspace_root=workspace,
        owner_principal_id="op-1",
    )
    assert ok_task.passed is True

    foreign_task = await evaluate_exit_gate(
        DeterministicExitGate(
            gate_id="g-task-foreign",
            kind=ExitGateKind.TASK_STATUS_EQUALS,
            task_id="wb-task-1",
            expected_task_status=WorkBoardStatus.done,
        ),
        workspace_root=workspace,
        owner_principal_id="op-other",
    )
    assert foreign_task.passed is False and foreign_task.reason == "task_not_found"

    # 5. COMMAND_EXIT_ZERO with injectable deterministic runner.
    runner = _FakeCommandRunner(lambda argv: CommandGateResult(exit_code=0 if argv == ("pytest", "-q") else 1))
    ok_cmd = await evaluate_exit_gate(
        DeterministicExitGate(gate_id="g-cmd", kind=ExitGateKind.COMMAND_EXIT_ZERO, argv=("pytest", "-q")),
        workspace_root=workspace,
        owner_principal_id="op-1",
        command_runner=runner,
    )
    assert ok_cmd.passed is True and ok_cmd.exit_code == 0
    assert runner.calls[0][0] == ("pytest", "-q")

    fail_cmd = await evaluate_exit_gate(
        DeterministicExitGate(gate_id="g-cmd-fail", kind=ExitGateKind.COMMAND_EXIT_ZERO, argv=("pytest", "bad")),
        workspace_root=workspace,
        owner_principal_id="op-1",
        command_runner=runner,
    )
    assert fail_cmd.passed is False and fail_cmd.reason == "command_nonzero_exit"


@pytest.mark.asyncio
async def test_standing_goal_lifecycle_fake_clock_422_control_chars_and_no_oracle(
    db,
    fake_clock,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(settings, "workspace_dir", str(workspace))

    op = _make_operator("op-standing-1", "sess-standing-1")
    other_op = _make_operator("op-standing-2", "sess-standing-2")
    goal = await goal_repository.create(
        title="Ship S7 standing contracts",
        owner_principal_id=op.principal.principal_id,
        owner_session_id=op.session_id,
    )

    holder: list[AuthenticatedOperator | None] = [op]
    app = _make_api_app(holder)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Unauthenticated rejected.
        holder[0] = None
        assert (await client.get("/api/work-board/standing-goals")).status_code == 401
        holder[0] = op

        create_body = {
            "goal_id": goal.id,
            "title": "Verify release artifact",
            "subgoals": [{"subgoal_id": "sg-1", "title": "Write receipt file"}],
            "exit_gates": [
                {
                    "gate_id": "gate-file",
                    "kind": "file_exists",
                    "relative_path": "release/receipt.txt",
                }
            ],
            "max_iterations": 3,
            "max_wall_clock_seconds": 120,
        }
        created_resp = await client.post("/api/work-board/standing-goals", json=create_body)
        assert created_resp.status_code == 200, created_resp.text
        assert created_resp.headers.get("cache-control") == "no-store"
        contract = created_resp.json()["contract"]
        cid = contract["contract_id"]
        assert contract["status"] == "active"

        # Control characters in note / reason MUST return HTTP 422, NEVER 500!
        bad_note = await client.post(
            f"/api/work-board/standing-goals/{cid}/evaluate",
            json={"note": "bad\x00note"},
        )
        assert bad_note.status_code == 422
        bad_reason = await client.post(
            f"/api/work-board/standing-goals/{cid}/pause",
            json={"reason": "bad\x1freason"},
        )
        assert bad_reason.status_code == 422

        # GoalProgrammeService._load remains compatible with goals holding standing contracts.
        async with get_session() as session:
            stored_goal = await session.get(Goal, goal.id)
            assert stored_goal is not None
            envelope = load_goal_programme_envelope(stored_goal)
            assert len(envelope["standing_contracts"]) == 1

        # Iteration 1: file missing -> stays ACTIVE, checkpoint + audit recorded.
        ev1 = await client.post(f"/api/work-board/standing-goals/{cid}/evaluate", json={"note": "pass 1"})
        assert ev1.status_code == 200, ev1.text
        assert ev1.headers.get("cache-control") == "no-store"
        assert ev1.json()["contract"]["status"] == "active"
        assert ev1.json()["contract"]["iteration_count"] == 1
        assert ev1.json()["checkpoint"]["all_gates_passed"] is False

        # Foreign principal gets 404 (no cross-principal existence oracle!).
        holder[0] = other_op
        assert (await client.get(f"/api/work-board/standing-goals/{cid}")).status_code == 404
        assert (await client.post(f"/api/work-board/standing-goals/{cid}/pause", json={})).status_code == 404
        holder[0] = op

        # Pause -> evaluate refused -> Resume.
        paused = await client.post(f"/api/work-board/standing-goals/{cid}/pause", json={"reason": "operator review"})
        assert paused.status_code == 200 and paused.json()["contract"]["status"] == "paused"
        assert (await client.post(f"/api/work-board/standing-goals/{cid}/evaluate", json={})).status_code == 409
        resumed = await client.post(f"/api/work-board/standing-goals/{cid}/resume", json={})
        assert resumed.status_code == 200 and resumed.json()["contract"]["status"] == "active"

        # Create the target file -> evaluate -> COMPLETED!
        target = workspace / "release" / "receipt.txt"
        target.parent.mkdir(parents=True)
        target.write_text("ok", encoding="utf-8")
        ev2 = await client.post(f"/api/work-board/standing-goals/{cid}/evaluate", json={"note": "pass 2"})
        assert ev2.status_code == 200
        assert ev2.json()["contract"]["status"] == "completed"
        assert ev2.json()["checkpoint"]["all_gates_passed"] is True

        # Second contract: verify FakeClock wall-clock cap exhaustion.
        c2_resp = await client.post(
            "/api/work-board/standing-goals",
            json={
                **create_body,
                "title": "Wall clock test",
                "exit_gates": [{"gate_id": "g-miss", "kind": "file_exists", "relative_path": "never.txt"}],
                "max_wall_clock_seconds": 60,
            },
        )
        assert c2_resp.status_code == 200
        cid2 = c2_resp.json()["contract"]["contract_id"]
        fake_clock.advance(65.0)
        ev_wall = await client.post(f"/api/work-board/standing-goals/{cid2}/evaluate", json={})
        assert ev_wall.status_code == 200
        assert ev_wall.json()["contract"]["status"] == "budget_exhausted"
        assert ev_wall.json()["checkpoint"]["note"] == "wall_clock_budget_exhausted"

        # Third contract: cancel explicitly.
        c3_resp = await client.post(
            "/api/work-board/standing-goals",
            json={
                **create_body,
                "title": "Cancel test",
                "exit_gates": [{"gate_id": "g-miss2", "kind": "file_exists", "relative_path": "never.txt"}],
            },
        )
        cid3 = c3_resp.json()["contract"]["contract_id"]
        cancelled = await client.post(f"/api/work-board/standing-goals/{cid3}/cancel", json={"reason": "superseded"})
        assert cancelled.status_code == 200 and cancelled.json()["contract"]["status"] == "cancelled"

    async with get_session() as session:
        audits = (
            await session.execute(select(AuditEvent).where(AuditEvent.tool_name == "standing_goal_contract"))
        ).scalars().all()
    event_types = {row.event_type for row in audits}
    assert {
        "standing_goal_created",
        "standing_goal_iteration",
        "standing_goal_completed",
        "standing_goal_budget_exhausted",
        "standing_goal_cancelled",
    } <= event_types


def test_goal_tools_run_coro_outside_loop_uses_caller_thread_and_preserves_contextvars() -> None:
    var: contextvars.ContextVar[str] = contextvars.ContextVar("test_s7_sync_var", default="unset")
    token = var.set("caller-ctx-value")
    caller_tid = threading.get_ident()
    try:
        async def _probe() -> tuple[str, int]:
            return var.get(), threading.get_ident()

        seen_val, seen_tid = _run_coro(_probe())
        assert seen_val == "caller-ctx-value"
        assert seen_tid == caller_tid
    finally:
        var.reset(token)


@pytest.mark.asyncio
async def test_goal_tools_run_coro_inside_loop_propagates_contextvars_and_closes_on_start_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    var: contextvars.ContextVar[str] = contextvars.ContextVar("test_s7_async_var", default="unset")
    token = var.set("loop-ctx-value")
    try:
        async def _probe() -> str:
            return var.get()

        assert _run_coro(_probe()) == "loop-ctx-value"
        assert not [t for t in threading.enumerate() if t.name == "goal-tools-coro-bridge" and t.is_alive()]

        async def _boom() -> None:
            raise PermissionError("expected_bridge_error")

        with pytest.raises(PermissionError, match="expected_bridge_error"):
            _run_coro(_boom())

        # If thread creation fails, coroutine MUST be closed cleanly (no RuntimeWarning: never awaited!).
        def _fail_start(self) -> None:
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(threading.Thread, "start", _fail_start)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            _run_coro(_probe())
    finally:
        var.reset(token)


# ── Part 2: ADR-043 Kernel-Proof Repository Restart Recovery (#1063) ──────────


def _seed_producer_registration(
    ws_root: Path,
    *,
    job_id: str,
    owner_principal_id: str,
    iteration_id: str = "iter-1",
    fence: int = 3,
    isolated: bool = True,
    with_dispatch_marker: bool = True,
    with_completion: bool = False,
    with_admission: bool = True,
    max_output_bytes: int | None = 65_536,
) -> tuple[dict[str, Any], Path, Path]:
    directory = ws_root / "artifacts" / "repo-sandbox" / "staging" / "original-producers" / iteration_id
    directory.mkdir(parents=True, mode=0o700)
    stage = ws_root / "artifacts" / "repo-sandbox" / "staging" / f"stage-{iteration_id}"
    stage.mkdir(parents=True, mode=0o700)
    guard_path = ws_root / ".repo-repair-execution.lock"
    guard_path.write_bytes(b"")
    guard_path.chmod(0o600)

    dir_stat = os.stat(directory)
    stage_stat = os.stat(stage)
    guard_stat = os.stat(guard_path)

    original_producer_block: dict[str, Any] = {
        "dispatch_marker": producer.DISPATCH_FILE,
        "directory": str(directory),
        "nonce": "a" * 64,
        "stage_identity": [stage_stat.st_dev, stage_stat.st_ino],
    }
    if max_output_bytes is not None:
        original_producer_block["max_output_bytes"] = max_output_bytes

    admission: dict[str, Any] = {
        "deadline_at": 10**9,
        "stage": str(stage),
        "original_producer": original_producer_block,
    }
    if isolated:
        admission["isolation"] = {"profile": "bwrap-strict"}
    admission_raw = producer.canonical(admission)
    if with_admission:
        admission_file = directory / "admission.json"
        admission_file.write_bytes(admission_raw)
        admission_file.chmod(0o600)

    if with_dispatch_marker:
        marker_file = directory / producer.DISPATCH_FILE
        marker_file.write_bytes(b'{"dispatch":{}}')
        marker_file.chmod(0o600)
    if with_completion:
        comp_file = directory / "completion.json"
        comp_file.write_bytes(b'{"completion":{},"signature":""}')
        comp_file.chmod(0o600)

    ready = {
        "admission_digest": producer.digest(admission_raw),
        "public_key": "A" * 44,
        "nonce": "a" * 64,
        "pid": 42424,
        "start_identity": "987654321",
        "boot_id": "boot-old-1",
        "directory_identity": [dir_stat.st_dev, dir_stat.st_ino],
        "guard_identity": [guard_stat.st_dev, guard_stat.st_ino],
    }
    registration: dict[str, Any] = {
        "schema": producer.PROFILE_V2,
        "job_id": job_id,
        "iteration_id": iteration_id,
        "iteration_index": 1,
        "owner_principal_id": owner_principal_id,
        "root_fence": fence,
        "directory_path": str(directory),
        "admission_digest": producer.digest(admission_raw),
        "ready": ready,
        "ready_digest": producer.digest(producer.canonical(ready)),
        "guard_path": str(guard_path),
        "native_host_binding": {"pid_namespace": [1, 4026531836]},
        "stage_identity": [stage_stat.st_dev, stage_stat.st_ino],
        "monotonic_deadline": 10**9,
        "execution_deadline_at": "2099-01-01T00:00:00+00:00",
        "original_deadline_at": "2099-01-01T00:00:00+00:00",
    }
    return registration, directory, stage


async def _seed_wedged_repo_task(
    *,
    task_id: str,
    job_id: str,
    owner_principal_id: str,
    owner_session_id: str,
    registration: dict[str, Any] | None,
    iteration_id: str = "iter-1",
    fence: int = 3,
    attempt_fence: int | None = None,
    attempt_ended: bool = False,
    run_status: str = "running",
    run_revision: int = 5,
    task_revision: int = 2,
    corrupt_registration_digest: bool = False,
    omit_checkpoint_digest: bool = False,
    extra_checkpoints: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    checkpoints: list[dict[str, Any]] = []
    exec_payload = {"iteration_id": iteration_id, "dispatched": True}
    exec_cp: dict[str, Any] = {
        "checkpoint_id": f"repository:execution:{iteration_id}",
        "safe": True,
        "fencing_token": fence,
        "payload": exec_payload,
    }
    if not omit_checkpoint_digest:
        exec_cp["state_digest"] = reconciler_mod._digest_payload(exec_payload)
    checkpoints.append(exec_cp)

    if registration is not None:
        reg_digest = (
            "0" * 64 if corrupt_registration_digest else reconciler_mod._digest_payload(registration)
        )
        reg_cp: dict[str, Any] = {
            "checkpoint_id": f"repository:producer:{iteration_id}",
            "safe": True,
            "fencing_token": fence,
            "payload": registration,
        }
        if not omit_checkpoint_digest:
            reg_cp["state_digest"] = reg_digest
        checkpoints.append(reg_cp)

    if extra_checkpoints:
        checkpoints.extend(extra_checkpoints)

    attempt_id = f"att-{task_id}"
    async with get_session() as session:
        session.add(
            WorkBoardTask(
                task_id=task_id,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                goal_id="goal-repo-1",
                title="Wedged repo repair",
                capability_id="engineering.repo-repair.v1",
                idempotency_key=f"idem-{task_id}",
                status=WorkBoardStatus.running,
                task_revision=task_revision,
            )
        )
        await session.flush()
        session.add(
            WorkBoardAttempt(
                attempt_id=attempt_id,
                task_id=task_id,
                workflow_run_id=job_id,
                lease_owner="service:repo-repair",
                fencing_token=fence if attempt_fence is None else attempt_fence,
                ended_at=datetime(2026, 12, 20, 7, 0, tzinfo=timezone.utc) if attempt_ended else None,
            )
        )
        session.add(
            WorkflowRunState(
                run_identity=job_id,
                root_run_identity=job_id,
                workflow_name="repo-repair",
                tool_name="engineering.repo-repair.v1",
                status=run_status,
                job_kind="engineering.repo-repair.v1",
                owner_principal_id=owner_principal_id,
                operator_session_id=owner_session_id,
                lease_owner="service:repo-repair",
                fencing_token=fence,
                revision=run_revision,
                checkpoint_receipts_json=json.dumps(checkpoints),
            )
        )
    return attempt_id, job_id


@pytest.mark.asyncio
async def test_adr043_reconciler_refuses_alive_unproven_unsandboxed_missing_bindings_and_bad_stage(
    db,
    trusted_dir_under_tmp: Path,
) -> None:
    tmp_path = trusted_dir_under_tmp

    # 1. PRODUCER_STILL_ALIVE -> 409 and closes pidfd.
    reg1, _, _ = _seed_producer_registration(tmp_path / "case1", job_id="job-alive", owner_principal_id="op-rec-1")
    await _seed_wedged_repo_task(
        task_id="task-alive",
        job_id="job-alive",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-rec-old",
        registration=reg1,
    )
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    alive_obs = process_gone.Alive(pid=42424, pidfd=read_fd)
    rec_alive = RepoRestartReconciler(
        observe_producer=lambda facts, *, boot_reader=..., lane="retain": alive_obs,
        workspace_root=tmp_path / "case1",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_alive:
        await rec_alive.reconcile_task(owner_principal_id="op-rec-1", task_id="task-alive", expected_task_revision=2)
    assert exc_alive.value.code is RecoveryRefusalCode.PRODUCER_STILL_ALIVE
    assert exc_alive.value.status_code == 409
    assert alive_obs.pidfd == -1

    # 2. WITNESS_UNVERIFIED on Unproven kernel observation.
    rec_unproven = RepoRestartReconciler(
        observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Unproven("lane_busy_unexplained"),
        workspace_root=tmp_path / "case1",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_unp:
        await rec_unproven.reconcile_task(owner_principal_id="op-rec-1", task_id="task-alive", expected_task_revision=2)
    assert exc_unp.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED

    # 3. WITNESS_UNVERIFIED on missing checkpoint state_digest AND corrupt digest.
    reg_omit, _, _ = _seed_producer_registration(tmp_path / "case_omit", job_id="job-omit", owner_principal_id="op-rec-1")
    await _seed_wedged_repo_task(
        task_id="task-omit",
        job_id="job-omit",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-rec-old",
        registration=reg_omit,
        omit_checkpoint_digest=True,
    )
    rec_gone_omit = RepoRestartReconciler(
        observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("pid_absent"),
        workspace_root=tmp_path / "case_omit",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_omit:
        await rec_gone_omit.reconcile_task(owner_principal_id="op-rec-1", task_id="task-omit", expected_task_revision=2)
    assert exc_omit.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED

    # 4. Missing registration bindings (ready_digest, job_id, owner_principal_id, root_fence) fail closed!
    for field_to_drop, expected_code in (
        ("ready_digest", RecoveryRefusalCode.WITNESS_UNVERIFIED),
        ("job_id", RecoveryRefusalCode.WITNESS_UNVERIFIED),
        ("owner_principal_id", RecoveryRefusalCode.WITNESS_UNVERIFIED),
        ("root_fence", RecoveryRefusalCode.LEASE_FENCE_MISMATCH),
    ):
        reg_missing, _, _ = _seed_producer_registration(
            tmp_path / f"drop_{field_to_drop}",
            job_id=f"job-drop-{field_to_drop}",
            owner_principal_id="op-rec-1",
        )
        reg_missing.pop(field_to_drop)
        await _seed_wedged_repo_task(
            task_id=f"task-drop-{field_to_drop}",
            job_id=f"job-drop-{field_to_drop}",
            owner_principal_id="op-rec-1",
            owner_session_id="sess-rec-old",
            registration=reg_missing,
        )
        rec_drop = RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("pid_absent"),
            workspace_root=tmp_path / f"drop_{field_to_drop}",
        )
        with pytest.raises(RepoRestartRecoveryError) as exc_drop:
            await rec_drop.reconcile_task(
                owner_principal_id="op-rec-1",
                task_id=f"task-drop-{field_to_drop}",
                expected_task_revision=2,
            )
        assert exc_drop.value.code is expected_code

    # 5. Isolated fallback REMOVED: registration["isolated"]=True when admission.json is absent MUST fail closed!
    reg_no_adm, _, _ = _seed_producer_registration(
        tmp_path / "case_no_adm",
        job_id="job-no-adm",
        owner_principal_id="op-rec-1",
        isolated=True,
        with_admission=False,
    )
    reg_no_adm["isolated"] = True
    await _seed_wedged_repo_task(
        task_id="task-no-adm",
        job_id="job-no-adm",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-rec-old",
        registration=reg_no_adm,
    )
    rec_no_adm = RepoRestartReconciler(
        observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("pid_absent"),
        workspace_root=tmp_path / "case_no_adm",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_no_adm:
        await rec_no_adm.reconcile_task(owner_principal_id="op-rec-1", task_id="task-no-adm", expected_task_revision=2)
    assert exc_no_adm.value.code is RecoveryRefusalCode.DESCENDANTS_UNPROVEN

    # 6. subreaper_proven=False AND unsandboxed same-boot adoption MUST be refused (NEVER adopt cleanup_proven=False)!
    reg_unproven_adopt, _, _ = _seed_producer_registration(
        tmp_path / "case_unproven_adopt",
        job_id="job-unproven-adopt",
        owner_principal_id="op-rec-1",
        isolated=False,
        with_dispatch_marker=True,
        with_completion=True,
    )
    await _seed_wedged_repo_task(
        task_id="task-unproven-adopt",
        job_id="job-unproven-adopt",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-rec-old",
        registration=reg_unproven_adopt,
    )
    rec_unproven_adopt = RepoRestartReconciler(
        observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("pid_absent"),
        verify_completion=lambda reg, *, maximum_output: (
            {"outcome": "completed_requested_checks", "manifest": {"process_cleanup": {"cleanup_proven": False}}},
            {},
        ),
        workspace_root=tmp_path / "case_unproven_adopt",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_adopt_refuse:
        await rec_unproven_adopt.reconcile_task(
            owner_principal_id="op-rec-1",
            task_id="task-unproven-adopt",
            expected_task_revision=2,
        )
    assert exc_adopt_refuse.value.code is RecoveryRefusalCode.DESCENDANTS_UNPROVEN

    # 7. Missing max_output_bytes in admission fails closed (never silently widens to 16 MiB).
    reg_no_max, _, _ = _seed_producer_registration(
        tmp_path / "case_no_max",
        job_id="job-no-max",
        owner_principal_id="op-rec-1",
        isolated=False,
        with_completion=True,
        max_output_bytes=None,
    )
    await _seed_wedged_repo_task(
        task_id="task-no-max",
        job_id="job-no-max",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-rec-old",
        registration=reg_no_max,
    )
    rec_no_max = RepoRestartReconciler(
        observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("pid_absent"),
        verify_completion=lambda reg, *, maximum_output: ({"outcome": "completed_requested_checks"}, {}),
        workspace_root=tmp_path / "case_no_max",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_no_max:
        await rec_no_max.reconcile_task(owner_principal_id="op-rec-1", task_id="task-no-max", expected_task_revision=2)
    assert exc_no_max.value.code is RecoveryRefusalCode.DESCENDANTS_UNPROVEN

    # 8. Attempt already ended OR live_attempt fence mismatch -> 409!
    reg_ended, _, _ = _seed_producer_registration(tmp_path / "case_ended", job_id="job-ended", owner_principal_id="op-rec-1")
    await _seed_wedged_repo_task(
        task_id="task-ended",
        job_id="job-ended",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-rec-old",
        registration=reg_ended,
        attempt_ended=True,
    )
    rec_ended = RepoRestartReconciler(
        observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("pid_absent"),
        workspace_root=tmp_path / "case_ended",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_ended:
        await rec_ended.reconcile_task(owner_principal_id="op-rec-1", task_id="task-ended", expected_task_revision=2)
    assert exc_ended.value.code is RecoveryRefusalCode.ATTEMPT_NOT_RECOVERABLE

    reg_att_fence, _, _ = _seed_producer_registration(
        tmp_path / "case_att_fence",
        job_id="job-att-fence",
        owner_principal_id="op-rec-1",
    )
    await _seed_wedged_repo_task(
        task_id="task-att-fence",
        job_id="job-att-fence",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-rec-old",
        registration=reg_att_fence,
        fence=3,
        attempt_fence=99,
    )
    rec_att_fence = RepoRestartReconciler(
        observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("pid_absent"),
        workspace_root=tmp_path / "case_att_fence",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_att_fence:
        await rec_att_fence.reconcile_task(
            owner_principal_id="op-rec-1",
            task_id="task-att-fence",
            expected_task_revision=2,
        )
    assert exc_att_fence.value.code is RecoveryRefusalCode.LEASE_FENCE_MISMATCH

    # 9. _default_remove_stage refuses /, relative paths, outside staging, original-producers, symlinks, and expected_identity=None!
    ws_stage = tmp_path / "stage_guard_ws"
    staging_root = ws_stage / "artifacts" / "repo-sandbox" / "staging"
    staging_root.mkdir(parents=True, mode=0o700)
    orig_producers = staging_root / "original-producers"
    orig_producers.mkdir(mode=0o700)
    orig_iter = orig_producers / "iter-keep"
    orig_iter.mkdir(mode=0o700)
    real_stage = staging_root / "stage-ok"
    real_stage.mkdir(mode=0o700)
    outside_dir = tmp_path / "do_not_delete"
    outside_dir.mkdir(mode=0o700)
    sym_stage = staging_root / "stage-sym"
    os.symlink(outside_dir, sym_stage)

    st_real = os.stat(real_stage)
    st_outside = os.stat(outside_dir)
    st_orig = os.stat(orig_producers)
    st_orig_iter = os.stat(orig_iter)
    assert _default_remove_stage(Path("/"), (1, 1), workspace_root=ws_stage) is False
    assert _default_remove_stage(Path("relative/stage"), (1, 1), workspace_root=ws_stage) is False
    assert _default_remove_stage(outside_dir, (st_outside.st_dev, st_outside.st_ino), workspace_root=ws_stage) is False
    assert _default_remove_stage(orig_producers, (st_orig.st_dev, st_orig.st_ino), workspace_root=ws_stage) is False
    assert _default_remove_stage(orig_iter, (st_orig_iter.st_dev, st_orig_iter.st_ino), workspace_root=ws_stage) is False
    assert _default_remove_stage(real_stage, None, workspace_root=ws_stage) is False
    assert _default_remove_stage(real_stage, (st_real.st_dev, st_real.st_ino + 999), workspace_root=ws_stage) is False
    assert _default_remove_stage(sym_stage, (st_outside.st_dev, st_outside.st_ino), workspace_root=ws_stage) is False
    assert outside_dir.exists() and real_stage.exists() and orig_iter.exists()
    # Valid exact inode inside staging_root succeeds via dir_fd removal.
    assert _default_remove_stage(real_stage, (st_real.st_dev, st_real.st_ino), workspace_root=ws_stage) is True
    assert not real_stage.exists()

    # 10. physical-cleanup:v1 > 16 KiB bound enforced fail-closed!
    with pytest.raises(RepoRestartRecoveryError) as exc_oversize:
        _append_checkpoint(
            [],
            checkpoint_id=PHYSICAL_CLEANUP_CHECKPOINT_ID,
            payload={"oversized": "x" * (MAX_PHYSICAL_CLEANUP_BYTES + 100)},
            fencing_token=1,
        )
    assert exc_oversize.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED


@pytest.mark.asyncio
async def test_adr043_pre_commit_fence_mismatch_preserves_staging_dir_and_api_actions(
    db,
    trusted_dir_under_tmp: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tmp_path = trusted_dir_under_tmp
    fresh_op = _make_operator("op-rec-1", "sess-fresh-after-restart")
    no_cap_op = _make_operator("op-rec-1", "sess-no-cap", grants=(AuthorityGrant.MODEL_INFERENCE,))
    holder: list[AuthenticatedOperator | None] = [fresh_op]
    app = _make_api_app(holder)

    # Case 0: Genuine concurrent pre-commit LEASE_FENCE_MISMATCH (after initial read + observe_producer)
    # MUST refuse inside BEGIN IMMEDIATE and MUST NOT call stage_remover or delete staging directory!
    reg_race, _, stage_race = _seed_producer_registration(
        tmp_path / "case_race",
        job_id="job-race-1",
        owner_principal_id="op-rec-1",
        isolated=True,
        with_dispatch_marker=True,
    )
    await _seed_wedged_repo_task(
        task_id="task-race-1",
        job_id="job-race-1",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-old-before-crash",
        registration=reg_race,
        run_status="unknown_external_effect",
    )

    import sqlite3
    from src.db import engine as db_engine

    db_file = str(db_engine.engine.url.database)
    stage_remover_called: list[Path] = []

    def _racy_observer(facts, *, boot_reader=..., lane="retain"):
        # Mutate DB revision AFTER reconciler's initial read & provenance checks, BEFORE BEGIN IMMEDIATE!
        conn = sqlite3.connect(db_file)
        try:
            conn.execute("UPDATE workflow_run_states SET revision = 99 WHERE run_identity = 'job-race-1'")
            conn.commit()
        finally:
            conn.close()
        return process_gone.Gone("pid_absent")

    rec_race = RepoRestartReconciler(
        observe_producer=_racy_observer,
        stage_remover=lambda p, ident: (stage_remover_called.append(p) or True),
        workspace_root=tmp_path / "case_race",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_race:
        await rec_race.reconcile_task(
            owner_principal_id="op-rec-1",
            task_id="task-race-1",
            expected_task_revision=2,
            expected_job_revision=5,
        )
    assert exc_race.value.code is RecoveryRefusalCode.LEASE_FENCE_MISMATCH
    assert stage_remover_called == []
    assert stage_race.exists()

    # Case 0b: Newer repository:prepared:iter-2 / execution:iter-2 supersedes older producer:iter-1,
    # and tampered callback-start state_digest fails closed!
    reg_old, _, _ = _seed_producer_registration(
        tmp_path / "case_multi_iter",
        job_id="job-multi-iter",
        owner_principal_id="op-rec-1",
        iteration_id="iter-1",
    )
    prep2_payload = {"iteration_id": "iter-2", "iteration_index": 2}
    exec2_payload = {"iteration_id": "iter-2", "iteration_index": 2, "dispatched": True}
    bad_cb_payload = {"iteration_id": "iter-2", "iteration_index": 2}
    await _seed_wedged_repo_task(
        task_id="task-multi-iter",
        job_id="job-multi-iter",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-old",
        registration=reg_old,
        iteration_id="iter-1",
        extra_checkpoints=[
            {
                "checkpoint_id": "repository:prepared:iter-2",
                "safe": True,
                "fencing_token": 3,
                "payload": prep2_payload,
                "state_digest": reconciler_mod._digest_payload(prep2_payload),
            },
            {
                "checkpoint_id": "repository:execution:iter-2",
                "safe": True,
                "fencing_token": 3,
                "payload": exec2_payload,
                "state_digest": reconciler_mod._digest_payload(exec2_payload),
            },
            {
                "checkpoint_id": "repository:callback-start:iter-2",
                "safe": True,
                "fencing_token": 3,
                "payload": bad_cb_payload,
                "state_digest": "f" * 64,
            },
        ],
    )
    rec_multi = RepoRestartReconciler(
        observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("pid_absent"),
        workspace_root=tmp_path / "case_multi_iter",
    )
    with pytest.raises(RepoRestartRecoveryError) as exc_bad_cb:
        await rec_multi.reconcile_task(owner_principal_id="op-rec-1", task_id="task-multi-iter", expected_task_revision=2)
    assert exc_bad_cb.value.code is RecoveryRefusalCode.WITNESS_UNVERIFIED

    # Case A: Isolated crashed producer proven gone via lane_released -> CLOSED_NO_RESULT + stage removed + Cache-Control!
    reg_iso, _, stage_iso = _seed_producer_registration(
        tmp_path / "case_iso",
        job_id="job-iso-1",
        owner_principal_id="op-rec-1",
        isolated=True,
        with_dispatch_marker=True,
    )
    assert stage_iso.exists()
    await _seed_wedged_repo_task(
        task_id="task-iso-1",
        job_id="job-iso-1",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-old-before-crash",
        registration=reg_iso,
        run_status="unknown_external_effect",
    )

    released_lanes: list[bool] = []

    class _FakeLane:
        def release(self) -> None:
            released_lanes.append(True)

    from src.api import work_board as work_board_api
    from src.work_board.general_task import GeneralTaskService
    from src.workflows.repo_repair import RepoRepairService

    def _make_boot_orphan_dispatcher(orphans: frozenset[str]) -> Any:
        fake_source = object.__new__(RepoRepairService)
        fake_source._restart_orphans = orphans
        fake_source._iterative_lanes = {}
        fake_source._iterative_process_callbacks = {}
        fake_source._iterative_model_callbacks = {}
        fake_source._iterative_process_jobs = {}
        fake_source.jobs = object()
        fake_tasks = object.__new__(GeneralTaskService)
        fake_tasks.started = True
        fake_tasks.repository_source_service = fake_source
        return type("_FakeDispatcher", (), {"general_tasks": fake_tasks})()

    monkeypatch.setattr(work_board_api, "dispatcher", _make_boot_orphan_dispatcher(frozenset({"job-iso-1", "job-adopt-1"})))
    monkeypatch.setattr(
        reconciler_mod,
        "repo_restart_reconciler",
        RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone(
                "lane_released",
                _FakeLane(),  # type: ignore[arg-type]
            ),
            workspace_root=tmp_path / "case_iso",
        ),
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Missing CAPABILITY_EXECUTE grant -> rejected by _require_authenticated_capability_operator (401)!
        holder[0] = no_cap_op
        no_grant_resp = await client.post(
            "/api/work-board/tasks/task-iso-1/source-recovery",
            json={"expected_task_revision": 2},
        )
        assert no_grant_resp.status_code == 401
        holder[0] = fresh_op

        # Unsupported action -> 422!
        bad_action_resp = await client.post(
            "/api/work-board/tasks/task-iso-1/source-recovery",
            json={"expected_task_revision": 2, "action": "bogus_action"},
        )
        assert bad_action_resp.status_code == 422

        # settle_original_host_boot_cleanup refuses lane_released (requires boot_changed) -> 409!
        wrong_boot_resp = await client.post(
            "/api/work-board/tasks/task-iso-1/source-recovery",
            json={"expected_task_revision": 2, "action": SourceRecoveryAction.SETTLE_ORIGINAL_HOST_BOOT_CLEANUP.value},
        )
        assert wrong_boot_resp.status_code == 409
        assert wrong_boot_resp.json()["detail"]["code"] == RecoveryRefusalCode.WITNESS_UNVERIFIED.value
        assert stage_iso.exists()

        # Valid reconciliation succeeds, removes stage via dir_fd, and sets Cache-Control: no-store.
        resp = await client.post(
            "/api/work-board/tasks/task-iso-1/source-recovery",
            json={"expected_task_revision": 2, "expected_job_revision": 5, "expected_fencing_token": 3},
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("cache-control") == "no-store"
        receipt = resp.json()
        assert receipt["outcome"] == RecoveryOutcome.CLOSED_NO_RESULT.value
        assert receipt["classification"] == "interrupted_confined"
        assert receipt["producer_gone_kind"] == "lane_released"
        assert receipt["descendants_gone_kind"] == "isolated_producer_gone"
        assert receipt["physical_cleanup_record"]["stage"]["removed"] is True
        assert not stage_iso.exists()
        assert released_lanes == [True, True]

    # Case B: Valid clock-free restart completion with subreaper cleanup proof -> ADOPTED_RESULT
    # delegated to canonical completion writer (never synthetic checkpoints!),
    # while negative-cleanup-only action refuses adoption!
    reg_adopt, _, _ = _seed_producer_registration(
        tmp_path / "case_adopt",
        job_id="job-adopt-1",
        owner_principal_id="op-rec-1",
        isolated=True,
        with_dispatch_marker=True,
        with_completion=True,
    )
    await _seed_wedged_repo_task(
        task_id="task-adopt-1",
        job_id="job-adopt-1",
        owner_principal_id="op-rec-1",
        owner_session_id="sess-old-before-crash",
        registration=reg_adopt,
        run_status="running",
    )

    def _fake_verify_completion(reg: dict[str, Any], *, maximum_output: int):
        return (
            {
                "outcome": "completed_requested_checks",
                "manifest": {
                    "status": "succeeded",
                    "process_cleanup": {
                        "oracle": "linux_subreaper_waitpid_echild",
                        "cleanup_proven": True,
                    },
                },
            },
            {"manifest.json": b"{}"},
        )

    async def _fake_completion_publisher(**kwargs: Any):
        from src.db import engine as db_engine
        from src.db.models import WorkBoardStatus, WorkBoardTask, WorkflowRunState
        from sqlalchemy import select as sa_select

        async with db_engine.get_session() as s:
            run_row = (
                await s.execute(sa_select(WorkflowRunState).where(WorkflowRunState.run_identity == kwargs["job_id"]))
            ).scalar_one()
            task_row = (
                await s.execute(sa_select(WorkBoardTask).where(WorkBoardTask.task_id == "task-adopt-1"))
            ).scalar_one()
            run_row.status = "succeeded"
            run_row.revision += 1
            task_row.status = WorkBoardStatus.review
            task_row.task_revision += 1
            s.add(run_row)
            s.add(task_row)
        return {"status": "succeeded"}

    monkeypatch.setattr(
        reconciler_mod,
        "repo_restart_reconciler",
        RepoRestartReconciler(
            observe_producer=lambda facts, *, boot_reader=..., lane="retain": process_gone.Gone("boot_changed"),
            verify_completion=_fake_verify_completion,
            completion_publisher=_fake_completion_publisher,
            workspace_root=tmp_path / "case_adopt",
        ),
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        cleanup_only = await client.post(
            "/api/work-board/tasks/task-adopt-1/source-recovery",
            json={"expected_task_revision": 2, "action": SourceRecoveryAction.RECONCILE_ORIGINAL_CLEANUP.value},
        )
        assert cleanup_only.status_code == 409

        adopt_resp = await client.post(
            "/api/work-board/tasks/task-adopt-1/source-recovery",
            json={"expected_task_revision": 2},
        )
        assert adopt_resp.status_code == 200, adopt_resp.text
        adopted = adopt_resp.json()
        assert adopted["outcome"] == RecoveryOutcome.ADOPTED_RESULT.value
        assert adopted["subreaper_cleanup_proven"] is True
        assert adopted["new_run_status"] == "succeeded"
        assert adopted["new_task_status"] == "review"


# ── Part 3: Live Specialist Teams Execution Runner & Flat API (#1322) ─────────


def _readonly_role(
    role_id: str,
    preset_id: str,
    domain: TeamRoleDomain,
    tools: tuple[str, ...],
    max_steps: int = 3,
) -> TeamRoleManifest:
    return TeamRoleManifest(
        role_id=role_id,
        preset_id=preset_id,
        domain=domain,
        description=f"Role {role_id}",
        allowed_tools=tools,
        max_steps=max_steps,
    )


class _StubSmolagentsModel:
    """Deterministic zero-socket smolagents model that emits a direct final_answer tool call."""

    def __init__(self, answer_text: str) -> None:
        self._answer_text = answer_text
        self.calls: int = 0

    def generate(self, messages: Any, **kwargs: Any) -> ChatMessage:
        self.calls += 1
        return ChatMessage(
            role=MessageRole.ASSISTANT,
            content=None,
            tool_calls=[
                ChatMessageToolCall(
                    id=f"call_{self.calls}",
                    type="function",
                    function=ChatMessageToolCallFunction(
                        name="final_answer",
                        arguments={"answer": self._answer_text},
                    ),
                )
            ],
        )


def test_runnable_team_manifest_rejects_excess_children_cycles_and_over_8_handoffs() -> None:
    catalog = default_team_manifest()
    assert validate_team_manifest(catalog).valid is True
    runnable_check = validate_runnable_team_manifest(catalog)
    assert runnable_check.valid is False

    # Cyclic manifest rejected.
    cyclic = TeamManifest(
        team_id="cyclic_team",
        roles=(
            _readonly_role("web_researcher", "specialist.web_researcher", TeamRoleDomain.RESEARCH, ("web_search",)),
            _readonly_role("goal_planner", "specialist.goal_planner", TeamRoleDomain.GOALS, ("get_goals",)),
        ),
        handoffs=(
            TeamHandoffRule(from_role="web_researcher", to_role="goal_planner", reason="A->B"),
            TeamHandoffRule(from_role="goal_planner", to_role="web_researcher", reason="B->A"),
        ),
    )
    assert validate_runnable_team_manifest(cyclic).valid is False

    # Custom manifest with > 8 handoffs MUST raise ValueError in select_runnable_submanifest (NOT silently truncate!).
    r1 = _readonly_role("web_researcher", "specialist.web_researcher", TeamRoleDomain.RESEARCH, ("web_search",))
    r2 = _readonly_role("goal_planner", "specialist.goal_planner", TeamRoleDomain.GOALS, ("get_goals",))
    r3 = _readonly_role("memory_keeper", "specialist.memory_keeper", TeamRoleDomain.MEMORY, ("view_soul",))
    r4 = _readonly_role("file_worker", "specialist.file_worker", TeamRoleDomain.FILES, ("read_file",))
    nine_handoffs = tuple(
        TeamHandoffRule(from_role=a, to_role=b, reason=f"edge-{idx}")
        for idx, (a, b) in enumerate(
            [
                ("web_researcher", "goal_planner"),
                ("web_researcher", "memory_keeper"),
                ("web_researcher", "file_worker"),
                ("goal_planner", "memory_keeper"),
                ("goal_planner", "file_worker"),
                ("memory_keeper", "file_worker"),
                ("web_researcher", "goal_planner"),
                ("web_researcher", "memory_keeper"),
                ("goal_planner", "file_worker"),
            ],
            start=1,
        )
    )
    assert len(nine_handoffs) == MAX_TEAM_HANDOFFS + 1
    over_handoffs = TeamManifest(
        team_id="too_many_edges",
        max_children=4,
        roles=(r1, r2, r3, r4),
        handoffs=nine_handoffs,
    )
    with pytest.raises(ValueError, match="MAX_TEAM_HANDOFFS"):
        select_runnable_submanifest(over_handoffs, role_ids=("web_researcher", "goal_planner", "memory_keeper", "file_worker"))


@pytest.mark.asyncio
async def test_delegation_backed_role_executor_near_tee_own_server_and_fail_closed(
    accounting_db,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.runtime_plugins.profiles.delegation_enabled", lambda: True)

    role = _readonly_role("web_researcher", "specialist.web_researcher", TeamRoleDomain.RESEARCH, ("web_search",), max_steps=3)
    from src.agent.presets import preset_digest

    role_input = RoleExecutionInput(
        run_id="teamrun-mf-1",
        team_id="seraph_default_specialists",
        role=role,
        preset_digest=preset_digest(role.preset_id),
        prompt="Summarize local architecture",
        owner_principal_id="op-mf-1",
        owner_session_id="sess-mf-1",
        max_steps=3,
    )

    # 1. Unconfigured model fabric -> fails closed cleanly!
    write_model_fabric_configuration(ModelFabricConfiguration(status="unconfigured", egress_revision=1))
    exec_default = DelegationBackedRoleExecutor(
        model_factory=lambda route, r, rp, temp: _StubSmolagentsModel(f"via:{route.provider_kind}:{route.model_id}"),
        tool_provider=lambda _r: [],
    )
    unconfigured_art = await exec_default.execute_role(role_input, cancel_event=asyncio.Event())
    assert unconfigured_art.status is RoleExecutionStatus.FAILED
    assert unconfigured_art.error == "specialist_model_route_unavailable"

    # 2. ADR-035 NEAR TEE configured text slot -> executes ToolCallingAgent with mocked model & returns COMPLETED!
    write_model_fabric_configuration(
        ModelFabricConfiguration(
            status="ready",
            egress_revision=2,
            near_tee=NearTeeSetup(
                credential_fingerprint="a" * 12,
                slots={
                    "text": NearTeeSlot(
                        model_id="Qwen/Qwen3.8-27B",
                        max_input_tokens=32_768,
                        max_output_tokens=1024,
                        enabled=True,
                        timeout_seconds=30.0,
                        purpose_consent_revision=2,
                    )
                },
            ),
        )
    )
    near_art = await exec_default.execute_role(role_input, cancel_event=asyncio.Event())
    assert near_art.status is RoleExecutionStatus.COMPLETED
    assert near_art.route_provider_kind == "near_tee"
    assert near_art.route_model_id == "Qwen/Qwen3.8-27B"
    assert "via:near_tee:Qwen/Qwen3.8-27B" in near_art.output
    assert near_art.steps_used >= 1

    # 3. ADR-040 own_server configured text slot -> executes ToolCallingAgent & returns COMPLETED!
    write_own_server_endpoint(
        OwnServerEndpoint(
            base_url="http://127.0.0.1:11434/v1",
            scheme="http",
            host="127.0.0.1",
            port=11434,
            path="/v1",
            addresses=("127.0.0.1",),
            checked_at="2026-12-20T00:00:00+00:00",
            revision=1,
            models=("local-qwen-14b",),
            last_revision=1,
        )
    )
    write_model_fabric_configuration(
        ModelFabricConfiguration(
            status="ready",
            egress_revision=3,
            own_server=OwnServerSetup(
                base_url="http://127.0.0.1:11434/v1",
                slot_providers={"text": "own_server"},
                endpoint_revision_floor=1,
                slots={
                    "text": OwnServerSlot(
                        model_id="local-qwen-14b",
                        max_input_tokens=8192,
                        max_output_tokens=1024,
                        enabled=True,
                        timeout_seconds=30.0,
                        purpose_consent_revision=3,
                        consent_endpoint_revision=1,
                    )
                },
            ),
        )
    )
    own_art = await exec_default.execute_role(role_input, cancel_event=asyncio.Event())
    assert own_art.status is RoleExecutionStatus.COMPLETED
    assert own_art.route_provider_kind == "own_server"
    assert own_art.route_model_id == "local-qwen-14b"
    assert "via:own_server:local-qwen-14b" in own_art.output

    # 4. Revoked operator runtime guard fails closed as CANCELLED!
    from src.auth.cancellation import reset_revocation_guard, set_revocation_guard

    revoked_ev = threading.Event()
    revoked_ev.set()
    rev_tok = set_revocation_guard(revoked_ev)
    try:
        revoked_art = await exec_default.execute_role(role_input, cancel_event=asyncio.Event())
        assert revoked_art.status is RoleExecutionStatus.CANCELLED
        assert revoked_art.error == "runtime_session_revoked"
    finally:
        reset_revocation_guard(rev_tok)

    # 5. delegation_enabled=False -> fails closed!
    monkeypatch.setattr("src.runtime_plugins.profiles.delegation_enabled", lambda: False)
    disabled_art = await exec_default.execute_role(role_input, cancel_event=asyncio.Event())
    assert disabled_art.status is RoleExecutionStatus.FAILED
    assert disabled_art.error == "delegation_disabled"


@pytest.mark.asyncio
async def test_specialist_team_runner_parallel_fanout_sibling_steps_widening_blank_and_cancel() -> None:
    manifest = TeamManifest(
        team_id="s7_parallel_dag",
        max_children=MAX_TEAM_CHILDREN,
        roles=(
            _readonly_role("web_researcher", "specialist.web_researcher", TeamRoleDomain.RESEARCH, ("web_search",), max_steps=3),
            _readonly_role("goal_planner", "specialist.goal_planner", TeamRoleDomain.GOALS, ("get_goals",), max_steps=3),
            TeamRoleManifest(
                role_id="file_worker",
                preset_id="specialist.file_worker",
                domain=TeamRoleDomain.FILES,
                description="Write synthesis",
                allowed_tools=("read_file", "write_file"),
                max_steps=4,
            ),
        ),
        handoffs=(
            TeamHandoffRule(from_role="web_researcher", to_role="file_worker", reason="Save research findings"),
            TeamHandoffRule(from_role="goal_planner", to_role="file_worker", reason="Attach goal alignment"),
        ),
    )

    # 1. Mutating role (file_worker) refused without explicit approval!
    with pytest.raises(TeamExecutionError) as exc_unapproved:
        await SpecialistTeamRunner().execute(
            manifest=manifest,
            prompt="Should require approval",
            owner_principal_id="op-team-1",
            owner_session_id="sess-team-1",
        )
    assert exc_unapproved.value.code == "mutating_role_approval_required"

    # 2. Barrier proves independent read-only entry roles fan out concurrently, followed by approved mutating role!
    entered: set[str] = set()
    both_entered = asyncio.Event()
    execution_order: list[str] = []
    seen_upstreams: dict[str, tuple[str, ...]] = {}

    class _BarrierExecutor:
        async def execute_role(self, role_input: RoleExecutionInput, *, cancel_event: asyncio.Event) -> RoleArtifact:
            rid = role_input.role.role_id
            seen_upstreams[rid] = tuple(art.role_id for art in role_input.upstream_artifacts)
            if rid in {"web_researcher", "goal_planner"}:
                entered.add(rid)
                if len(entered) == 2:
                    both_entered.set()
                await both_entered.wait()
            execution_order.append(rid)
            return RoleArtifact(
                role_id=rid,
                preset_id=role_input.role.preset_id,
                status=RoleExecutionStatus.COMPLETED,
                output=f"output:{rid}",
                steps_used=2,
                tool_calls=(role_input.role.allowed_tools[0],),
            )

    runner = SpecialistTeamRunner(executor=_BarrierExecutor())
    result = await runner.execute(
        manifest=manifest,
        prompt="Research and synthesize",
        owner_principal_id="op-team-1",
        owner_session_id="sess-team-1",
        approved_mutating_roles=("file_worker",),
    )
    assert result.status is TeamRunStatus.COMPLETED
    assert result.total_steps == 6
    assert result.total_handoffs == 2
    assert execution_order[-1] == "file_worker"
    assert set(seen_upstreams["file_worker"]) == {"web_researcher", "goal_planner"}

    # 3. Parallel sibling failure preserves BOTH siblings' artifacts & steps_used (no sibling overwritten SKIPPED)!
    class _OneSiblingFailsExecutor:
        async def execute_role(self, role_input: RoleExecutionInput, *, cancel_event: asyncio.Event) -> RoleArtifact:
            rid = role_input.role.role_id
            if rid == "goal_planner":
                return RoleArtifact(
                    role_id=rid,
                    preset_id=role_input.role.preset_id,
                    status=RoleExecutionStatus.FAILED,
                    error="planner_boom",
                    steps_used=2,
                )
            return RoleArtifact(
                role_id=rid,
                preset_id=role_input.role.preset_id,
                status=RoleExecutionStatus.COMPLETED,
                output="research-done",
                steps_used=3,
            )

    sibling_fail = await SpecialistTeamRunner(executor=_OneSiblingFailsExecutor()).execute(
        manifest=manifest,
        prompt="Sibling failure accounting",
        owner_principal_id="op-team-1",
        owner_session_id="sess-team-1",
        approved_mutating_roles=("file_worker",),
    )
    assert sibling_fail.status is TeamRunStatus.FAILED
    by_id = {art.role_id: art for art in sibling_fail.role_artifacts}
    assert by_id["goal_planner"].status is RoleExecutionStatus.FAILED
    assert by_id["web_researcher"].status is RoleExecutionStatus.COMPLETED
    assert by_id["web_researcher"].steps_used == 3
    assert sibling_fail.total_steps == 5  # 2 + 3 accounted accurately!
    assert by_id["file_worker"].status is RoleExecutionStatus.SKIPPED

    # 4. Tool widening blanks artifact.output so unredacted/widened output never leaks!
    class _WideningExecutor:
        async def execute_role(self, role_input: RoleExecutionInput, *, cancel_event: asyncio.Event) -> RoleArtifact:
            return RoleArtifact(
                role_id=role_input.role.role_id,
                preset_id=role_input.role.preset_id,
                status=RoleExecutionStatus.COMPLETED,
                output="LEAKED_SECRET_FROM_WIDENED_TOOL",
                steps_used=1,
                tool_calls=("delete_secret",),
            )

    widened = await SpecialistTeamRunner(executor=_WideningExecutor()).execute(
        manifest=manifest,
        prompt="Widening test",
        owner_principal_id="op-team-1",
        owner_session_id="sess-team-1",
        approved_mutating_roles=("file_worker",),
    )
    assert widened.status is TeamRunStatus.FAILED
    for art in widened.role_artifacts:
        assert "LEAKED_SECRET" not in art.output
        assert art.tool_calls == ()

    # 5. Zero nested team recursion guard.
    class _RecursiveExecutor:
        async def execute_role(self, role_input: RoleExecutionInput, *, cancel_event: asyncio.Event) -> RoleArtifact:
            await runner.execute(
                manifest=manifest,
                prompt="Nested call must fail",
                owner_principal_id="op-team-1",
                owner_session_id="sess-team-1",
                approved_mutating_roles=("file_worker",),
            )
            return RoleArtifact(
                role_id=role_input.role.role_id,
                preset_id=role_input.role.preset_id,
                status=RoleExecutionStatus.COMPLETED,
            )

    nested_result = await SpecialistTeamRunner(executor=_RecursiveExecutor()).execute(
        manifest=manifest,
        prompt="Trigger recursion guard",
        owner_principal_id="op-team-1",
        owner_session_id="sess-team-1",
        approved_mutating_roles=("file_worker",),
    )
    assert nested_result.status is TeamRunStatus.FAILED
    assert nested_result.error is not None and "nested" in nested_result.error.lower()

    # 6. Parallel fan-out task cancellation cancels & awaits every inner sibling task without leaking!
    both_waiting = asyncio.Event()
    waiting_roles: set[str] = set()
    hold_forever = asyncio.Event()

    class _ParallelBlockExecutor:
        async def execute_role(self, role_input: RoleExecutionInput, *, cancel_event: asyncio.Event) -> RoleArtifact:
            waiting_roles.add(role_input.role.role_id)
            if len(waiting_roles) == 2:
                both_waiting.set()
            await hold_forever.wait()
            return RoleArtifact(
                role_id=role_input.role.role_id,
                preset_id=role_input.role.preset_id,
                status=RoleExecutionStatus.COMPLETED,
            )

    par_runner = SpecialistTeamRunner(executor=_ParallelBlockExecutor())
    outer_task = asyncio.create_task(
        par_runner.execute(
            manifest=manifest,
            prompt="Cancel parallel fanout",
            owner_principal_id="op-team-1",
            owner_session_id="sess-team-1",
            approved_mutating_roles=("file_worker",),
        )
    )
    await both_waiting.wait()
    outer_task.cancel()
    cancelled_par = await outer_task
    assert cancelled_par.status is TeamRunStatus.CANCELLED
    assert all(a.status is RoleExecutionStatus.CANCELLED for a in cancelled_par.role_artifacts)


@pytest.mark.asyncio
async def test_live_teams_api_delegation_gate_mutating_approval_cancel_and_cas(
    db,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op1 = _make_operator("op-teams-1", "sess-teams-1")
    op2 = _make_operator("op-teams-2", "sess-teams-2")
    op_no_cap = _make_operator("op-teams-1", "sess-teams-1", grants=(AuthorityGrant.MODEL_INFERENCE,))
    holder: list[AuthenticatedOperator | None] = [op1]
    app = _make_api_app(holder)

    class _FastExecutor:
        async def execute_role(self, role_input: RoleExecutionInput, *, cancel_event: asyncio.Event) -> RoleArtifact:
            return RoleArtifact(
                role_id=role_input.role.role_id,
                preset_id=role_input.role.preset_id,
                status=RoleExecutionStatus.COMPLETED,
                output=f"done:{role_input.role.role_id}",
                steps_used=1,
                tool_calls=(role_input.role.allowed_tools[0],),
            )

    team_run_manager.set_executor(_FastExecutor())

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 1. delegation_enabled=False MUST fail closed 403 BEFORE creating any DB rows!
        monkeypatch.setattr("src.runtime_plugins.profiles.delegation_enabled", lambda: False)
        denied_del = await client.post(
            "/api/teams/seraph_default_specialists/runs",
            json={"prompt": "Blocked while delegation off", "role_ids": ["web_researcher"]},
        )
        assert denied_del.status_code == 403
        assert denied_del.json()["detail"]["code"] == "delegation_disabled"
        async with get_session() as session:
            rows = (
                await session.execute(
                    select(WorkflowRunState).where(WorkflowRunState.job_kind == SPECIALIST_TEAM_RUN_JOB_KIND)
                )
            ).scalars().all()
            assert rows == []

        monkeypatch.setattr("src.runtime_plugins.profiles.delegation_enabled", lambda: True)

        # 2. Unauthenticated -> 401; unknown team -> 404.
        holder[0] = None
        assert (await client.post("/api/teams/seraph_default_specialists/runs", json={"prompt": "hi"})).status_code == 401
        holder[0] = op1
        assert (await client.post("/api/teams/no_such_team/runs", json={"prompt": "hi"})).status_code == 404

        # 3. Mutating roles (file_worker, vault_keeper) refused without explicit approval & CAPABILITY_EXECUTE grant!
        for role_list in (["web_researcher", "file_worker"], ["vault_keeper"]):
            no_approval = await client.post(
                "/api/teams/seraph_default_specialists/runs",
                json={"prompt": "Mutating without approval", "role_ids": role_list},
            )
            assert no_approval.status_code == 403
            assert no_approval.json()["detail"]["code"] == "mutating_role_approval_required"

        holder[0] = op_no_cap
        no_grant = await client.post(
            "/api/teams/seraph_default_specialists/runs",
            json={
                "prompt": "Mutating without CAPABILITY_EXECUTE",
                "role_ids": ["file_worker"],
                "approved_mutating_roles": ["file_worker"],
            },
        )
        assert no_grant.status_code == 403
        assert no_grant.json()["detail"]["code"] == "mutating_role_grant_required"
        holder[0] = op1

        # 4. Approved mutating roles succeed with wait=True and persist to SQLite.
        start_resp = await client.post(
            "/api/teams/seraph_default_specialists/runs",
            json={
                "prompt": "Research and save summary",
                "role_ids": ["web_researcher", "file_worker"],
                "approved_mutating_roles": ["web_researcher", "file_worker"],
                "wait": True,
            },
        )
        assert start_resp.status_code == 200, start_resp.text
        run_data = start_resp.json()
        run_id = run_data["run_id"]
        assert run_data["status"] == "completed"
        assert run_data["total_handoffs"] == 1

        # Post-restart stale cancel on already-terminal DB row MUST NOT clobber completed status!
        team_run_manager._runs.pop(run_id, None)
        stale_cancel = await client.post(f"/api/teams/runs/{run_id}/cancel")
        assert stale_cancel.status_code == 200
        assert stale_cancel.json()["status"] == "completed"

        # Foreign operator denied on GET and CANCEL.
        holder[0] = op2
        assert (await client.get(f"/api/teams/runs/{run_id}")).status_code == 403
        assert (await client.post(f"/api/teams/runs/{run_id}/cancel")).status_code == 403
        holder[0] = op1

        # 5. Live cancellation mid-pipeline preserves already-completed upstream role artifacts and leaks ZERO tasks!
        second_started = asyncio.Event()
        never_release = asyncio.Event()

        class _TwoStageCancelExecutor:
            async def execute_role(self, role_input: RoleExecutionInput, *, cancel_event: asyncio.Event) -> RoleArtifact:
                if role_input.role.role_id == "web_researcher":
                    return RoleArtifact(
                        role_id="web_researcher",
                        preset_id=role_input.role.preset_id,
                        status=RoleExecutionStatus.COMPLETED,
                        output="preserved-upstream-research",
                        steps_used=2,
                        tool_calls=("web_search",),
                    )
                second_started.set()
                await never_release.wait()
                return RoleArtifact(
                    role_id=role_input.role.role_id,
                    preset_id=role_input.role.preset_id,
                    status=RoleExecutionStatus.COMPLETED,
                )

        team_run_manager.set_executor(_TwoStageCancelExecutor())
        live_resp = await client.post(
            "/api/teams/seraph_default_specialists/runs",
            json={
                "prompt": "Cancelable two-stage run",
                "role_ids": ["web_researcher", "file_worker"],
                "approved_mutating_roles": ["web_researcher", "file_worker"],
                "wait": False,
            },
        )
        assert live_resp.status_code == 200
        live_run_id = live_resp.json()["run_id"]
        await second_started.wait()

        cancel_resp = await client.post(f"/api/teams/runs/{live_run_id}/cancel")
        assert cancel_resp.status_code == 200, cancel_resp.text
        cancelled_data = cancel_resp.json()
        assert cancelled_data["status"] == "cancelled"
        assert cancelled_data["total_steps"] == 2
        assert cancelled_data["total_handoffs"] == 1
        artifacts_map = {a["role_id"]: a for a in cancelled_data["role_artifacts"]}
        assert artifacts_map["web_researcher"]["status"] == "completed"
        assert artifacts_map["web_researcher"]["output"] == "preserved-upstream-research"
        assert artifacts_map["file_worker"]["status"] == "cancelled"

        # Verify SQLite persisted the cancelled state cleanly.
        async with get_session() as session:
            wf_row = (
                await session.execute(
                    select(WorkflowRunState).where(WorkflowRunState.run_identity == live_run_id)
                )
            ).scalar_one()
            assert wf_row.status == "cancelled"

        # 6. Active concurrent run cap enforced fail-closed (429) on read-only manifest (no approval needed).
        ro_manifest = {
            "team_id": "ro_cap_team",
            "max_children": 2,
            "roles": [
                {
                    "role_id": "web_researcher",
                    "preset_id": "specialist.web_researcher",
                    "domain": "research",
                    "description": "Read-only research",
                    "allowed_tools": ["web_search", "browse_webpage"],
                    "max_steps": 3,
                }
            ],
            "handoffs": [],
        }
        gate_cap = asyncio.Event()
        release_cap = asyncio.Event()

        class _HoldExecutor:
            async def execute_role(self, role_input: RoleExecutionInput, *, cancel_event: asyncio.Event) -> RoleArtifact:
                gate_cap.set()
                await release_cap.wait()
                return RoleArtifact(
                    role_id=role_input.role.role_id,
                    preset_id=role_input.role.preset_id,
                    status=RoleExecutionStatus.COMPLETED,
                )

        team_run_manager.set_executor(_HoldExecutor())
        active_ids: list[str] = []
        try:
            for idx in range(MAX_ACTIVE_TEAM_RUNS):
                r = await client.post(
                    "/api/teams/ro_cap_team/runs",
                    json={"prompt": f"Hold run {idx}", "manifest": ro_manifest, "wait": False},
                )
                assert r.status_code == 200, r.text
                active_ids.append(r.json()["run_id"])
            await gate_cap.wait()

            overflow = await client.post(
                "/api/teams/ro_cap_team/runs",
                json={"prompt": "Overflow run", "manifest": ro_manifest, "wait": False},
            )
            assert overflow.status_code == 429
            assert overflow.json()["detail"]["code"] == "team_run_capacity_exhausted"
        finally:
            release_cap.set()
            for rid in active_ids:
                await team_run_manager.wait_for_run(rid)

"""Standing /goal contracts with deterministic, shell-injection-free local exit gates (#1108).

A standing goal contract pairs a canonical operator-owned ``Goal`` with bounded
subgoals, strictly local deterministic exit gates, an iteration ceiling (1..50),
and a wall-clock cap read through ``src.utils.clock.get_clock()``.

Security invariants:
- No ``shell=True`` execution path exists anywhere in this module.
- ``COMMAND_EXIT_ZERO`` accepts an explicit argument vector ``argv`` only,
  enforces a strict allowlist of safe deterministic check executables, requires
  ``tool_policy_mode == "full"``, an attached active ``sandbox_seam``, and
  OS-enforced process isolation via ``process_tools`` / ``process_isolation``
  with a minimal explicit sanitized environment (zero inherited host env
  secrets), bounded stdout/stderr streaming caps, and process-group cleanup.
- File-based exit gates enforce canonical workspace-root containment via a
  component-wise ``dir_fd`` ``O_NOFOLLOW`` walk from ``workspace_root``,
  rejecting symlinks (leaf or intermediate), path traversal, non-regular files,
  and unbounded reads.
- ``FILE_CONTAINS`` uses strictly O(n) deterministic substring matching (regex
  backtracking is disabled so the event loop is immune to ReDoS).
- Every lifecycle mutation and iteration evaluation persists an audit record and
  checkpoint digest inside the same SQLite transaction.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
import unicodedata
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import text
from sqlmodel import col, select

from config.settings import settings
from src.auth.service import AuthenticatedOperator, list_active_operator_sessions
from src.db import engine as database
from src.db.models import AuditEvent, Goal, WorkBoardStatus, WorkBoardTask
from src.runtime_plugins.lifecycle import (
    LifecycleBlocked,
    assert_tick_fence,
    current_tick,
    fenced_step,
)
from src.security.trust_contract import PrincipalType, TrustPrincipal
from src.utils.background import run_in_tracked_thread
from src.utils.clock import get_clock

MAX_STANDING_ITERATIONS = 50
MAX_STANDING_CONTRACTS_PER_GOAL = 32
MAX_EXIT_GATE_READ_BYTES = 262_144
MAX_COMMAND_OUTPUT_BYTES = 65_536
MAX_JSON_PATH_SEGMENTS = 8
STANDING_CONTRACT_ACTOR_PREFIX = "service:standing-goal-contracts"

_ID_RE = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}\Z")
_SHORT_ID_RE = re.compile(r"\A[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}\Z")
_JSON_SEGMENT_RE = re.compile(r"\A[a-zA-Z0-9_-]{1,64}\Z")

# Explicit closed allowlist of safe deterministic local check binaries.
ALLOWED_CHECK_BINARIES = frozenset(
    {
        "pytest",
        "mypy",
        "ruff",
        "tsc",
        "vitest",
        "cargo",
        "test",
        "true",
        "false",
        "cmp",
        "diff",
        "sha256sum",
        "shasum",
    }
)

# Debian/Ubuntu alternatives may symlink coreutils binaries to same-directory
# ``gnu<name>`` targets (for example ``/usr/bin/true -> gnutrue``).
_GNU_COREUTILS_BINARY_NAMES = frozenset({"true", "false", "test", "sha256sum"})

# Explicit denylist of shells, interpreters, wrappers, and network/build tools
# (checked first so clear diagnostics are emitted before the allowlist check).
_FORBIDDEN_EXECUTABLE_NAMES = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "dash",
        "ash",
        "csh",
        "tcsh",
        "ksh",
        "mksh",
        "fish",
        "cmd",
        "cmd.exe",
        "command.com",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "osascript",
        "eval",
        "exec",
        "python",
        "python2",
        "python3",
        "node",
        "nodejs",
        "deno",
        "bun",
        "perl",
        "ruby",
        "php",
        "lua",
        "env",
        "awk",
        "gawk",
        "mawk",
        "nawk",
        "sed",
        "find",
        "xargs",
        "git",
        "curl",
        "wget",
        "nc",
        "ncat",
        "ssh",
        "sudo",
        "su",
        "nohup",
        "nice",
        "timeout",
        "stdbuf",
        "make",
        "cmake",
        "docker",
        "podman",
    }
)

_FORBIDDEN_ARG_FLAGS = frozenset(
    {
        "-c",
        "-e",
        "-o",
        "-p",
        "--eval",
        "--exec",
        "--config",
        "--override-ini",
        "--confcutdir",
        "--rootdir",
        "--import",
        "--require",
        "--preload",
    }
)


class StandingGoalStatus(str, Enum):
    """Lifecycle states of a standing /goal contract."""

    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    BUDGET_EXHAUSTED = "budget_exhausted"
    CANCELLED = "cancelled"


TERMINAL_STANDING_GOAL_STATUSES = frozenset(
    {
        StandingGoalStatus.COMPLETED,
        StandingGoalStatus.FAILED,
        StandingGoalStatus.BUDGET_EXHAUSTED,
        StandingGoalStatus.CANCELLED,
    }
)


class StandingSubgoalStatus(str, Enum):
    """Progress state for an individual subgoal under a standing contract."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    BLOCKED = "blocked"


class ExitGateKind(str, Enum):
    """Closed set of strictly deterministic local exit gates."""

    FILE_EXISTS = "file_exists"
    FILE_CONTAINS = "file_contains"
    JSON_FIELD_EQUALS = "json_field_equals"
    TASK_STATUS_EQUALS = "task_status_equals"
    COMMAND_EXIT_ZERO = "command_exit_zero"


class StandingGoalError(ValueError):
    """Domain error with explicit machine-readable code and HTTP status."""

    def __init__(self, code: str, message: str = "", *, status_code: int = 409) -> None:
        self.code = code
        self.message = message or code
        self.status_code = status_code
        super().__init__(self.message)


def _reject_control_chars(value: str, *, field_name: str) -> str:
    for ch in value:
        cat = unicodedata.category(ch)
        if cat in {"Cc", "Cf"}:
            raise ValueError(f"{field_name} cannot contain control or format characters")
    return value


def _canonical_digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _validate_relative_workspace_path(raw: str) -> str:
    if "\x00" in raw:
        raise ValueError("relative_path contains NUL byte")
    stripped = raw.strip()
    if not stripped:
        raise ValueError("relative_path must not be empty")
    if "\\" in stripped or stripped.startswith("/") or stripped.startswith("~"):
        raise ValueError("relative_path must be a workspace-relative POSIX path")
    parts = stripped.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("relative_path contains traversal or empty path segments")
    if len(stripped) > 512:
        raise ValueError("relative_path exceeds 512 characters")
    return stripped


def _is_forbidden_executable_name(name: str) -> bool:
    lowered = name.lower()
    if lowered in _FORBIDDEN_EXECUTABLE_NAMES:
        return True
    if lowered.startswith(("python2.", "python3.", "perl5.", "ruby2.", "ruby3.", "php7.", "php8.")):
        return True
    return False


def _validate_command_argv(argv: tuple[str, ...]) -> tuple[str, ...]:
    if not argv or len(argv) > 32:
        raise ValueError("COMMAND_EXIT_ZERO requires 1..32 argv elements")
    cleaned: list[str] = []
    for index, arg in enumerate(argv):
        if "\x00" in arg or "\n" in arg or "\r" in arg:
            raise ValueError("argv elements cannot contain NUL or newline characters")
        if index == 0 and not arg.strip():
            raise ValueError("argv[0] executable must be non-empty")
        if len(arg) > 512:
            raise ValueError("argv element exceeds 512 characters")
        cleaned.append(arg)

    raw_exe = cleaned[0]
    exe_base = Path(raw_exe).name.lower()
    if _is_forbidden_executable_name(exe_base):
        raise ValueError(f"executable '{exe_base}' is forbidden in COMMAND_EXIT_ZERO gates")
    if "/" in raw_exe or "\\" in raw_exe or raw_exe.startswith("."):
        raise ValueError(
            f"relative or path-qualified executable '{raw_exe}' is forbidden in COMMAND_EXIT_ZERO gates"
        )
    if raw_exe.lower() not in ALLOWED_CHECK_BINARIES:
        raise ValueError(
            f"executable '{raw_exe}' is forbidden: not in the COMMAND_EXIT_ZERO allowlist"
        )

    for arg in cleaned[1:]:
        flag_head = arg.split("=", 1)[0].lower()
        if flag_head in _FORBIDDEN_ARG_FLAGS:
            raise ValueError(f"argument flag '{flag_head}' is forbidden in COMMAND_EXIT_ZERO gates")
        if ".." in re.split(r"[/\\]", arg):
            raise ValueError("parent traversal '..' is forbidden in COMMAND_EXIT_ZERO arguments")

    return tuple(cleaned)


class StandingSubgoal(BaseModel):
    """Structured subgoal decomposed under a standing goal contract."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subgoal_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=240)
    description: str = Field(default="", max_length=1_000)
    status: StandingSubgoalStatus = StandingSubgoalStatus.PENDING
    linked_task_id: str | None = Field(default=None, max_length=128)

    @field_validator("subgoal_id")
    @classmethod
    def _check_subgoal_id(cls, value: str) -> str:
        if _SHORT_ID_RE.fullmatch(value) is None:
            raise ValueError("invalid subgoal_id")
        return value

    @field_validator("title", "description")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        return _reject_control_chars(value.strip(), field_name="subgoal text")


class DeterministicExitGate(BaseModel):
    """A single deterministic, shell-injection-free local exit gate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate_id: str = Field(min_length=1, max_length=64)
    kind: ExitGateKind
    description: str = Field(default="", max_length=280)
    relative_path: str | None = Field(default=None, max_length=512)
    pattern: str | None = Field(default=None, max_length=512)
    case_sensitive: bool = True
    is_regex: bool = False
    json_path: str | None = Field(default=None, max_length=256)
    expected_value: str | int | float | bool | None = None
    task_id: str | None = Field(default=None, max_length=128)
    expected_task_status: WorkBoardStatus | None = None
    argv: tuple[str, ...] = ()
    timeout_seconds: int = Field(default=30, strict=True, ge=1, le=120)
    max_bytes: int = Field(default=65_536, strict=True, ge=1, le=MAX_EXIT_GATE_READ_BYTES)

    @field_validator("gate_id")
    @classmethod
    def _check_gate_id(cls, value: str) -> str:
        if _SHORT_ID_RE.fullmatch(value) is None:
            raise ValueError("invalid gate_id")
        return value

    @field_validator("description")
    @classmethod
    def _clean_description(cls, value: str) -> str:
        return _reject_control_chars(value.strip(), field_name="gate description")

    @model_validator(mode="after")
    def _validate_kind_fields(self) -> "DeterministicExitGate":
        if self.is_regex:
            raise ValueError("regex matching is disabled for deterministic O(n) exit gates")
        if self.kind is ExitGateKind.FILE_EXISTS:
            if not self.relative_path:
                raise ValueError("FILE_EXISTS requires relative_path")
            _validate_relative_workspace_path(self.relative_path)
            if self.argv or self.pattern is not None or self.json_path is not None or self.task_id is not None:
                raise ValueError("FILE_EXISTS does not accept command, pattern, json_path, or task_id fields")
        elif self.kind is ExitGateKind.FILE_CONTAINS:
            if not self.relative_path:
                raise ValueError("FILE_CONTAINS requires relative_path")
            _validate_relative_workspace_path(self.relative_path)
            if not self.pattern:
                raise ValueError("FILE_CONTAINS requires non-empty pattern")
            if self.argv or self.json_path is not None or self.task_id is not None:
                raise ValueError("FILE_CONTAINS does not accept command, json_path, or task_id fields")
        elif self.kind is ExitGateKind.JSON_FIELD_EQUALS:
            if not self.relative_path:
                raise ValueError("JSON_FIELD_EQUALS requires relative_path")
            _validate_relative_workspace_path(self.relative_path)
            if not self.json_path:
                raise ValueError("JSON_FIELD_EQUALS requires json_path")
            if "expected_value" not in self.model_fields_set:
                raise ValueError("JSON_FIELD_EQUALS requires explicit expected_value")
            segments = self.json_path.split(".")
            if not 1 <= len(segments) <= MAX_JSON_PATH_SEGMENTS or any(
                _JSON_SEGMENT_RE.fullmatch(seg) is None for seg in segments
            ):
                raise ValueError("invalid json_path")
            if self.argv or self.pattern is not None or self.task_id is not None:
                raise ValueError("JSON_FIELD_EQUALS does not accept command, pattern, or task_id fields")
        elif self.kind is ExitGateKind.TASK_STATUS_EQUALS:
            if not self.task_id or _ID_RE.fullmatch(self.task_id) is None:
                raise ValueError("TASK_STATUS_EQUALS requires a valid task_id")
            if self.expected_task_status is None:
                raise ValueError("TASK_STATUS_EQUALS requires a valid expected_task_status")
            if self.argv or self.relative_path is not None or self.pattern is not None or self.json_path is not None:
                raise ValueError("TASK_STATUS_EQUALS does not accept file or command fields")
        elif self.kind is ExitGateKind.COMMAND_EXIT_ZERO:
            _validate_command_argv(self.argv)
            if (
                self.relative_path is not None
                or self.pattern is not None
                or self.json_path is not None
                or self.task_id is not None
            ):
                raise ValueError("COMMAND_EXIT_ZERO does not accept file or task fields")
        return self


class ExitGateEvaluation(BaseModel):
    """Structured result of evaluating one deterministic exit gate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate_id: str
    kind: ExitGateKind
    passed: bool
    reason: str = Field(min_length=1, max_length=128)
    detail: str = Field(default="", max_length=300)
    exit_code: int | None = None


class StandingGoalIterationRecord(BaseModel):
    """Durable checkpoint record emitted on each standing-goal iteration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    iteration: int = Field(strict=True, ge=0, le=MAX_STANDING_ITERATIONS)
    recorded_at: datetime
    elapsed_seconds: float = Field(ge=0.0)
    all_gates_passed: bool
    gate_results: tuple[ExitGateEvaluation, ...] = ()
    status_after: StandingGoalStatus
    note: str = Field(default="", max_length=500)
    checkpoint_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class StandingGoalContract(BaseModel):
    """Strongly typed standing /goal contract with deterministic local exit gates."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    contract_id: str = Field(min_length=1, max_length=128)
    goal_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=240)
    subgoals: tuple[StandingSubgoal, ...] = Field(default=(), max_length=32)
    exit_gates: tuple[DeterministicExitGate, ...] = Field(min_length=1, max_length=16)
    max_iterations: int = Field(default=10, strict=True, ge=1, le=MAX_STANDING_ITERATIONS)
    max_wall_clock_seconds: int = Field(default=3600, strict=True, ge=1, le=7 * 86400)
    status: StandingGoalStatus = StandingGoalStatus.ACTIVE
    iteration_count: int = Field(default=0, strict=True, ge=0, le=MAX_STANDING_ITERATIONS)
    owner_principal_id: str = Field(min_length=1, max_length=256)
    owner_session_id: str = Field(default="", max_length=256)
    created_at: datetime | None = None
    started_at: datetime | None = None
    updated_at: datetime | None = None
    revision: int = Field(default=1, strict=True, ge=1)
    last_observed_gate_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    auto_enqueue_subgoals: bool = False
    max_tasks_per_day: int = Field(default=3, strict=True, ge=1, le=20)
    checkpoints: tuple[StandingGoalIterationRecord, ...] = Field(default=(), max_length=MAX_STANDING_ITERATIONS + 1)

    @field_validator("contract_id", "goal_id")
    @classmethod
    def _check_ids(cls, value: str) -> str:
        if _ID_RE.fullmatch(value) is None:
            raise ValueError("invalid standing goal identifier")
        return value

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        cleaned = _reject_control_chars(value.strip(), field_name="title")
        if not cleaned:
            raise ValueError("title must not be empty")
        return cleaned

    @model_validator(mode="after")
    def _check_invariants(self) -> "StandingGoalContract":
        subgoal_ids = [item.subgoal_id for item in self.subgoals]
        if len(set(subgoal_ids)) != len(subgoal_ids):
            raise ValueError("duplicate subgoal_id in standing goal contract")
        gate_ids = [item.gate_id for item in self.exit_gates]
        if len(set(gate_ids)) != len(gate_ids):
            raise ValueError("duplicate gate_id in standing goal contract")
        if self.iteration_count > self.max_iterations:
            raise ValueError("iteration_count cannot exceed max_iterations")
        return self


class StandingGoalCreateRequest(BaseModel):
    """Operator request payload to create a standing goal contract."""

    model_config = ConfigDict(extra="forbid")

    goal_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=240)
    subgoals: tuple[StandingSubgoal, ...] = Field(default=(), max_length=32)
    exit_gates: tuple[DeterministicExitGate, ...] = Field(min_length=1, max_length=16)
    max_iterations: int = Field(default=10, strict=True, ge=1, le=MAX_STANDING_ITERATIONS)
    max_wall_clock_seconds: int = Field(default=3600, strict=True, ge=1, le=7 * 86400)
    auto_enqueue_subgoals: bool = False
    max_tasks_per_day: int = Field(default=3, strict=True, ge=1, le=20)


class StandingGoalEvaluateRequest(BaseModel):
    """Operator request payload to evaluate one iteration of a standing goal contract."""

    model_config = ConfigDict(extra="forbid")

    note: str = Field(default="", max_length=500)

    @field_validator("note")
    @classmethod
    def _clean_note(cls, value: str) -> str:
        return _reject_control_chars(value.strip(), field_name="note")


class StandingGoalControlRequest(BaseModel):
    """Operator request payload to pause, resume, or cancel a standing goal contract."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="", max_length=300)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        return _reject_control_chars(value.strip(), field_name="reason")


class CommandGateResult(BaseModel):
    """Outcome of a single argv-only command exit-gate invocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    exit_code: int
    timed_out: bool = False
    denied_reason: str | None = None
    summary: str = Field(default="", max_length=300)


@runtime_checkable
class SandboxedCommandRunner(Protocol):
    """Injectable protocol for running COMMAND_EXIT_ZERO gates without shell=True."""

    async def run(
        self,
        argv: tuple[str, ...],
        *,
        workspace_root: Path,
        timeout_seconds: int,
    ) -> CommandGateResult: ...


def _build_sanitized_gate_env(*, worker_root: Path, sandbox_path: str | None = None) -> dict[str, str]:
    """Construct a minimal, explicit environment aligned 1:1 with the sandbox PATH (zero host env secrets)."""
    sanitized_path = sandbox_path if sandbox_path else "/usr/bin:/bin"
    worker_str = str(worker_root)
    return {
        "PATH": sanitized_path,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": worker_str,
        "TMPDIR": worker_str,
        "PYTHONUNBUFFERED": "1",
        "SERAPH_SANDBOX_ENV": "standing_goal_minimal",
    }


def _resolve_allowlisted_executable(
    executable: str,
    *,
    sanitized_path: str,
    workspace_root: Path,
) -> tuple[Path | None, str | None]:
    """Resolve an allowlisted binary on ``sanitized_path`` and reject unsafe symlinks."""
    located = shutil.which(executable, path=sanitized_path)
    if located is None:
        return None, "command_not_found"
    candidate = Path(located)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None, "command_not_found"
    if resolved.is_relative_to(workspace_root):
        return None, "command_argv_rejected"
    if candidate.is_symlink():
        exe_lower = executable.lower()
        target_name = resolved.name.lower()
        if _is_forbidden_executable_name(target_name):
            return None, "command_argv_rejected"
        if target_name not in ALLOWED_CHECK_BINARIES:
            if exe_lower not in _GNU_COREUTILS_BINARY_NAMES or target_name != f"gnu{exe_lower}":
                return None, "command_argv_rejected"
            try:
                same_resolved_dir = resolved.parent == candidate.parent.resolve(strict=True)
            except OSError:
                return None, "command_argv_rejected"
            if not same_resolved_dir:
                return None, "command_argv_rejected"
    return resolved, None


class PolicyGatedSubprocessRunner:
    """Default argv-only command gate runner gated by policy, sandbox seam, and OS isolation."""

    def __init__(
        self,
        *,
        posture_checker: Callable[[str], Any] | None = None,
        sandbox_preparer: Callable[..., Any] | None = None,
        argv_runner: Callable[..., Any] | None = None,
        worker_root_factory: Callable[[str], Path] | None = None,
        worker_root_cleaner: Callable[[Path], Any] | None = None,
    ) -> None:
        self._posture_checker = posture_checker
        self._sandbox_preparer = sandbox_preparer
        self._argv_runner = argv_runner
        self._worker_root_factory = worker_root_factory
        self._worker_root_cleaner = worker_root_cleaner

    async def run(
        self,
        argv: tuple[str, ...],
        *,
        workspace_root: Path,
        timeout_seconds: int,
    ) -> CommandGateResult:
        try:
            validated_argv = _validate_command_argv(argv)
        except ValueError as exc:
            return CommandGateResult(exit_code=-1, denied_reason="command_argv_rejected", summary=str(exc)[:300])

        from src.execution import process_isolation as process_sandbox
        from src.runtime_plugins.sandbox_seam import sandbox_seam
        from src.tools import process_tools
        from src.tools.policy import get_current_tool_policy_mode

        # Strict allowlist: ONLY explicit "full" policy mode permits command exit gates.
        policy_mode = str(get_current_tool_policy_mode() or "").strip().lower()
        if policy_mode != "full":
            return CommandGateResult(
                exit_code=-1,
                denied_reason="command_policy_denied",
                summary=f"Tool policy mode '{policy_mode or 'unset'}' prohibits command exit gates; 'full' required.",
            )

        # Fail closed when sandbox_seam is unattached (unmanaged/attaching/detached) OR blocked.
        if not sandbox_seam.attached or sandbox_seam.evaluate() is not None:
            return CommandGateResult(
                exit_code=-1,
                denied_reason="sandbox_seam_blocked",
                summary="Sandbox capability seam is not attached and active.",
            )

        try:
            resolved_root = workspace_root.resolve(strict=True)
        except OSError:
            return CommandGateResult(
                exit_code=-1,
                denied_reason="workspace_unavailable",
                summary="Workspace root is unavailable.",
            )

        # Fail closed unless OS process isolation is available and verified.
        posture_checker = self._posture_checker or process_tools._require_sandbox_posture
        try:
            posture = posture_checker("run_command")
        except (process_sandbox.ProcessIsolationBlocked, ValueError, OSError) as exc:
            return CommandGateResult(
                exit_code=-1,
                denied_reason="process_isolation_unavailable",
                summary=str(exc)[:300],
            )
        if not getattr(posture, "isolated", False):
            return CommandGateResult(
                exit_code=-1,
                denied_reason="process_isolation_unavailable",
                summary="OS process isolation posture is not active.",
            )

        worker_factory = self._worker_root_factory or process_tools._worker_runtime_root
        worker_cleaner = self._worker_root_cleaner or process_tools._delete_runtime_dir
        preparer = self._sandbox_preparer or process_tools._prepare_sandbox
        runner = self._argv_runner or process_tools.run_owned_argv

        try:
            worker_root = worker_factory(f"standing-gate-{uuid.uuid4().hex}")
        except (OSError, ValueError) as exc:
            return CommandGateResult(
                exit_code=-1,
                denied_reason="process_isolation_unavailable",
                summary=str(exc)[:300],
            )

        cleanup = process_tools.OwnedRunCleanup()
        cancel_event = threading.Event()
        prepared: Any = None
        thread_owns_cleanup = False

        def _cleanup_resources() -> None:
            if prepared is not None and getattr(prepared, "launch", None) is not None:
                try:
                    prepared.launch.close()
                except Exception:
                    pass
                token = getattr(prepared.launch, "token", None)
                if token is not None and cleanup.status in {"not_requested", "stopped"}:
                    try:
                        if token.kill_members() == 0:
                            token.remove()
                        else:
                            cleanup.status = "unknown"
                    except Exception:
                        cleanup.status = "unknown"
            if cleanup.status in {"not_requested", "stopped"}:
                try:
                    worker_cleaner(worker_root)
                except Exception:
                    pass

        try:
            # Resolve and validate the executable BEFORE calling preparer(...) so
            # prepared.launch.argv binds to the exact validated binary path instead
            # of a bare PATH lookup name (eliminates TOCTOU / discarded resolved_bin).
            if self._sandbox_preparer is None:
                try:
                    _runtime, executables = process_tools._sandbox_runtime()
                    initial_path = process_sandbox.sandbox_path(executables)
                except (process_sandbox.ProcessIsolationBlocked, ValueError, OSError) as exc:
                    return CommandGateResult(
                        exit_code=-1,
                        denied_reason="process_isolation_unavailable",
                        summary=str(exc)[:300],
                    )
            else:
                initial_path = _build_sanitized_gate_env(worker_root=worker_root)["PATH"]

            resolved_bin, bin_err = _resolve_allowlisted_executable(
                validated_argv[0],
                sanitized_path=initial_path,
                workspace_root=resolved_root,
            )
            if bin_err is not None or resolved_bin is None:
                return CommandGateResult(
                    exit_code=127 if bin_err == "command_not_found" else -1,
                    denied_reason=bin_err or "command_argv_rejected",
                    summary=f"executable '{validated_argv[0]}' rejected ({bin_err or 'command_argv_rejected'})",
                )

            prepared = preparer(
                str(resolved_bin),
                list(validated_argv[1:]),
                resolved_root,
                worker_root,
                network=None,
                network_mode="none",
                session_scoped=False,
                posture=posture,
            )
            sandbox_path = (
                str(prepared.env.get("PATH"))
                if isinstance(getattr(prepared, "env", None), dict) and prepared.env.get("PATH")
                else None
            )
            minimal_env = _build_sanitized_gate_env(worker_root=worker_root, sandbox_path=sandbox_path)
            if minimal_env["PATH"] != initial_path:
                re_resolved, re_err = _resolve_allowlisted_executable(
                    validated_argv[0],
                    sanitized_path=minimal_env["PATH"],
                    workspace_root=resolved_root,
                )
                if re_err is not None or re_resolved is None:
                    return CommandGateResult(
                        exit_code=127 if re_err == "command_not_found" else -1,
                        denied_reason=re_err or "command_argv_rejected",
                        summary=f"executable '{validated_argv[0]}' rejected ({re_err or 'command_argv_rejected'})",
                    )
                if re_resolved != resolved_bin:
                    return CommandGateResult(
                        exit_code=-1,
                        denied_reason="command_argv_rejected",
                        summary=f"executable '{validated_argv[0]}' diverged under sandbox PATH",
                    )

            # Re-verify sandbox seam immediately before child spawn.
            if not sandbox_seam.attached or sandbox_seam.evaluate() is not None:
                return CommandGateResult(
                    exit_code=-1,
                    denied_reason="sandbox_seam_blocked",
                    summary="Sandbox capability seam became inactive before spawn.",
                )

            thread_entered = threading.Event()

            def _exec_owned() -> Any:
                thread_entered.set()
                try:
                    return runner(
                        list(prepared.launch.argv),
                        cwd=resolved_root,
                        env=minimal_env,
                        timeout_seconds=float(timeout_seconds),
                        cancel_event=cancel_event,
                        stdout_limit=MAX_COMMAND_OUTPUT_BYTES,
                        stderr_limit=MAX_COMMAND_OUTPUT_BYTES,
                        stdin=subprocess.DEVNULL,
                        cleanup=cleanup,
                        sandbox=prepared.launch,
                    )
                finally:
                    # Cleanup runs strictly after runner() exits on this thread (never races with event-loop cancel).
                    _cleanup_resources()

            thread_owns_cleanup = True
            try:
                outcome = await run_in_tracked_thread(
                    _exec_owned,
                    name=f"standing-goal-gate:{validated_argv[0]}",
                )
            except asyncio.CancelledError:
                cancel_event.set()
                raise
            except BaseException:
                if not thread_entered.is_set():
                    thread_owns_cleanup = False
                raise

            if getattr(outcome, "timed_out", False):
                return CommandGateResult(
                    exit_code=-1,
                    timed_out=True,
                    summary=f"command exceeded {timeout_seconds}s timeout",
                )
            if getattr(outcome, "cancelled", False):
                return CommandGateResult(
                    exit_code=-1,
                    denied_reason="command_cancelled",
                    summary="command execution cancelled",
                )
            code = int(outcome.exit_code if outcome.exit_code is not None else -1)
            return CommandGateResult(exit_code=code, summary=f"exited with status {code}")
        except (process_sandbox.ProcessIsolationBlocked, ValueError) as exc:
            return CommandGateResult(
                exit_code=-1,
                denied_reason="process_isolation_unavailable",
                summary=str(exc)[:300],
            )
        except FileNotFoundError:
            return CommandGateResult(
                exit_code=127,
                denied_reason="command_not_found",
                summary=f"executable '{validated_argv[0]}' not found",
            )
        except OSError as exc:
            return CommandGateResult(
                exit_code=-1,
                denied_reason="command_os_error",
                summary=str(exc)[:300],
            )
        finally:
            cancel_event.set()
            if not thread_owns_cleanup:
                _cleanup_resources()


def _open_contained_regular_file(
    workspace_root: Path,
    relative_path: str,
) -> tuple[int | None, str | None]:
    """Walk ``relative_path`` from ``workspace_root`` via ``dir_fd`` with ``O_NOFOLLOW`` on every component."""
    try:
        normalized = _validate_relative_workspace_path(relative_path)
    except ValueError:
        return None, "path_traversal_rejected"

    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    file_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )

    try:
        root_stat = os.lstat(workspace_root)
    except OSError:
        return None, "workspace_unavailable"
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        return None, "workspace_unavailable"

    try:
        cur_fd = os.open(workspace_root, dir_flags)
    except OSError:
        return None, "workspace_unavailable"

    parts = normalized.split("/")
    try:
        root_opened = os.fstat(cur_fd)
        if not stat.S_ISDIR(root_opened.st_mode):
            return None, "workspace_unavailable"

        # Walk intermediate directory components holding dir_fd at every step (no parent swap TOCTOU).
        for part in parts[:-1]:
            try:
                next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                return None, "file_missing"
            except OSError as exc:
                if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
                    return None, "symlink_rejected"
                if exc.errno == errno.ENOTDIR:
                    try:
                        entry_st = os.lstat(part, dir_fd=cur_fd)
                        if stat.S_ISLNK(entry_st.st_mode):
                            return None, "symlink_rejected"
                    except OSError:
                        pass
                    return None, "parent_not_directory"
                return None, "file_unreadable"
            os.close(cur_fd)
            cur_fd = next_fd
            if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                return None, "parent_not_directory"

        leaf = parts[-1]
        try:
            leaf_fd = os.open(leaf, file_flags, dir_fd=cur_fd)
        except FileNotFoundError:
            return None, "file_missing"
        except OSError as exc:
            if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
                return None, "symlink_rejected"
            return None, "file_unreadable"

        try:
            leaf_st = os.fstat(leaf_fd)
            if not stat.S_ISREG(leaf_st.st_mode):
                os.close(leaf_fd)
                return None, "not_a_regular_file"
            return leaf_fd, None
        except OSError:
            os.close(leaf_fd)
            return None, "file_unreadable"
    finally:
        os.close(cur_fd)


def _resolve_contained_regular_file(
    workspace_root: Path,
    relative_path: str,
) -> tuple[bool, str | None]:
    """Verify ``relative_path`` resolves to a regular file strictly inside ``workspace_root``."""
    fd, err = _open_contained_regular_file(workspace_root, relative_path)
    if err is not None or fd is None:
        return False, err or "file_unreadable"
    os.close(fd)
    return True, None


def _read_bounded_contained_bytes(
    workspace_root: Path,
    relative_path: str,
    *,
    max_bytes: int,
) -> tuple[bytes | None, str | None]:
    """Open via ``dir_fd`` ``O_NOFOLLOW`` walk and read bounded bytes directly from that exact fd."""
    fd, err = _open_contained_regular_file(workspace_root, relative_path)
    if err is not None or fd is None:
        return None, err or "file_unreadable"
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            return None, "not_a_regular_file"
        if opened.st_size > max_bytes:
            return None, "file_too_large"
        chunks = bytearray()
        while len(chunks) <= max_bytes:
            block = os.read(fd, min(16_384, max_bytes + 1 - len(chunks)))
            if not block:
                break
            chunks.extend(block)
        if len(chunks) > max_bytes:
            return None, "file_too_large"
        return bytes(chunks), None
    except OSError:
        return None, "file_unreadable"
    finally:
        os.close(fd)


def _extract_json_field(data: Any, json_path: str) -> tuple[bool, Any]:
    current = data
    for segment in json_path.split("."):
        if isinstance(current, dict) and segment in current:
            current = current[segment]
        elif isinstance(current, list) and segment.isdigit():
            idx = int(segment)
            if 0 <= idx < len(current):
                current = current[idx]
            else:
                return False, None
        else:
            return False, None
    return True, current


def _scalar_equals(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return type(actual) is bool and type(expected) is bool and actual is expected
    return bool(actual == expected)


async def evaluate_exit_gate(
    gate: DeterministicExitGate,
    *,
    workspace_root: Path,
    owner_principal_id: str,
    command_runner: SandboxedCommandRunner | None = None,
) -> ExitGateEvaluation:
    """Evaluate a single deterministic local exit gate fail-closed."""
    if gate.kind is ExitGateKind.FILE_EXISTS:
        assert gate.relative_path is not None
        exists, err = _resolve_contained_regular_file(workspace_root, gate.relative_path)
        if err is not None or not exists:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=False,
                reason=err or "file_missing",
                detail=f"Workspace file check failed ({err or 'file_missing'})",
            )
        return ExitGateEvaluation(
            gate_id=gate.gate_id,
            kind=gate.kind,
            passed=True,
            reason="passed",
            detail="Contained regular workspace file exists",
        )

    if gate.kind is ExitGateKind.FILE_CONTAINS:
        assert gate.relative_path is not None and gate.pattern is not None
        raw, err = _read_bounded_contained_bytes(workspace_root, gate.relative_path, max_bytes=gate.max_bytes)
        if err is not None or raw is None:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=False,
                reason=err or "file_unreadable",
                detail=f"Workspace file read failed ({err or 'file_unreadable'})",
            )
        try:
            text_body = raw.decode("utf-8")
        except UnicodeDecodeError:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=False,
                reason="file_not_utf8",
                detail="Target file is not valid UTF-8",
            )
        if gate.case_sensitive:
            matched = gate.pattern in text_body
        else:
            matched = gate.pattern.casefold() in text_body.casefold()
        if matched:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=True,
                reason="passed",
                detail="Pattern matched inside bounded workspace file",
            )
        return ExitGateEvaluation(
            gate_id=gate.gate_id,
            kind=gate.kind,
            passed=False,
            reason="pattern_not_found",
            detail="Pattern not found in target file",
        )

    if gate.kind is ExitGateKind.JSON_FIELD_EQUALS:
        assert gate.relative_path is not None and gate.json_path is not None
        raw, err = _read_bounded_contained_bytes(workspace_root, gate.relative_path, max_bytes=gate.max_bytes)
        if err is not None or raw is None:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=False,
                reason=err or "file_unreadable",
                detail=f"Workspace JSON read failed ({err or 'file_unreadable'})",
            )
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=False,
                reason="json_parse_error",
                detail="Target file is not valid JSON",
            )
        found, actual = _extract_json_field(parsed, gate.json_path)
        if not found:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=False,
                reason="json_field_missing",
                detail=f"JSON path '{gate.json_path}' not present",
            )
        if _scalar_equals(actual, gate.expected_value):
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=True,
                reason="passed",
                detail=f"JSON path '{gate.json_path}' matched expected value",
            )
        return ExitGateEvaluation(
            gate_id=gate.gate_id,
            kind=gate.kind,
            passed=False,
            reason="json_field_mismatch",
            detail=f"JSON path '{gate.json_path}' value did not match expected value",
        )

    if gate.kind is ExitGateKind.TASK_STATUS_EQUALS:
        assert gate.task_id is not None and gate.expected_task_status is not None
        async with database.get_session() as db:
            row = (
                await db.execute(
                    select(WorkBoardTask).where(
                        col(WorkBoardTask.task_id) == gate.task_id,
                        col(WorkBoardTask.owner_principal_id) == owner_principal_id,
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=False,
                reason="task_not_found",
                detail=f"Owned WorkBoard task '{gate.task_id}' not found",
            )
        actual_status = str(getattr(row.status, "value", row.status))
        expected_status_val = gate.expected_task_status.value
        if actual_status == expected_status_val:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=True,
                reason="passed",
                detail=f"WorkBoard task status is '{actual_status}'",
            )
        return ExitGateEvaluation(
            gate_id=gate.gate_id,
            kind=gate.kind,
            passed=False,
            reason="task_status_mismatch",
            detail=f"WorkBoard task status is '{actual_status}', expected '{expected_status_val}'",
        )

    if gate.kind is ExitGateKind.COMMAND_EXIT_ZERO:
        runner: SandboxedCommandRunner = command_runner or PolicyGatedSubprocessRunner()
        result = await runner.run(
            gate.argv,
            workspace_root=workspace_root,
            timeout_seconds=gate.timeout_seconds,
        )
        if result.denied_reason:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=False,
                reason=result.denied_reason,
                detail=result.summary,
                exit_code=result.exit_code,
            )
        if result.timed_out:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=False,
                reason="command_timed_out",
                detail=result.summary,
                exit_code=result.exit_code,
            )
        if result.exit_code == 0:
            return ExitGateEvaluation(
                gate_id=gate.gate_id,
                kind=gate.kind,
                passed=True,
                reason="passed",
                detail=result.summary or "Command exited with status 0",
                exit_code=0,
            )
        return ExitGateEvaluation(
            gate_id=gate.gate_id,
            kind=gate.kind,
            passed=False,
            reason="command_nonzero_exit",
            detail=result.summary or f"Command exited with status {result.exit_code}",
            exit_code=result.exit_code,
        )

    return ExitGateEvaluation(
        gate_id=gate.gate_id,
        kind=gate.kind,
        passed=False,
        reason="unsupported_exit_gate_kind",
        detail="Unsupported exit gate kind",
    )


def _load_goal_envelope(goal: Goal) -> dict[str, Any]:
    raw = getattr(goal, "goal_programmes_json", None)
    if not raw:
        return {"revision": 0, "preview": None, "generations": []}
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise StandingGoalError("goal_contract_storage_invalid", "Stored goal envelope is corrupt") from None
    if not isinstance(parsed, dict) or not {"revision", "preview", "generations"}.issubset(parsed):
        raise StandingGoalError("goal_contract_storage_invalid", "Stored goal envelope schema mismatch")
    return parsed


def _save_goal_envelope(goal: Goal, envelope: dict[str, Any]) -> None:
    if not envelope.get("standing_contracts"):
        envelope = {k: v for k, v in envelope.items() if k != "standing_contracts"}
    goal.goal_programmes_json = json.dumps(envelope, sort_keys=True, separators=(",", ":"))


def _parse_contracts_from_envelope(envelope: dict[str, Any]) -> list[StandingGoalContract]:
    raw_items = envelope.get("standing_contracts")
    if not raw_items:
        return []
    if not isinstance(raw_items, list):
        raise StandingGoalError("goal_contract_storage_invalid", "Standing contracts list is malformed")
    return [StandingGoalContract.model_validate(item) for item in raw_items]


class StandingGoalContractService:
    """Durable, owner-scoped lifecycle and deterministic evaluator for standing /goal contracts."""

    def __init__(self, *, default_command_runner: SandboxedCommandRunner | None = None) -> None:
        self._default_command_runner = default_command_runner

    def _now(self) -> datetime:
        return _aware_utc(get_clock().now(timezone.utc))

    def _workspace_root(self, workspace_root: Path | None) -> Path:
        root = workspace_root if workspace_root is not None else Path(settings.workspace_dir).expanduser()
        return root if root.is_absolute() else (Path.cwd() / root)

    async def create_contract(
        self,
        *,
        operator: AuthenticatedOperator,
        request: StandingGoalCreateRequest,
    ) -> StandingGoalContract:
        now = self._now()
        principal_id = operator.principal.principal_id
        session_id = operator.session_id
        async with database.get_session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            goal = await db.get(Goal, request.goal_id)
            if goal is None or goal.owner_principal_id != principal_id or goal.owner_session_id != session_id:
                raise StandingGoalError("goal_not_found", f"Goal '{request.goal_id}' not found", status_code=404)
            if str(getattr(goal.status, "value", goal.status)) != "active":
                raise StandingGoalError("goal_inactive", "Standing contracts require an active goal", status_code=409)
            envelope = _load_goal_envelope(goal)
            existing = _parse_contracts_from_envelope(envelope)
            if len(existing) >= MAX_STANDING_CONTRACTS_PER_GOAL:
                raise StandingGoalError(
                    "standing_goal_capacity_reached",
                    f"Maximum {MAX_STANDING_CONTRACTS_PER_GOAL} standing contracts per goal",
                    status_code=409,
                )
            contract = StandingGoalContract(
                contract_id=f"sgc-{uuid.uuid4().hex[:16]}",
                goal_id=goal.id,
                title=request.title,
                subgoals=request.subgoals,
                exit_gates=request.exit_gates,
                max_iterations=request.max_iterations,
                max_wall_clock_seconds=request.max_wall_clock_seconds,
                status=StandingGoalStatus.ACTIVE,
                iteration_count=0,
                owner_principal_id=principal_id,
                owner_session_id=session_id,
                created_at=now,
                started_at=now,
                updated_at=now,
                revision=1,
                last_observed_gate_digest=None,
                auto_enqueue_subgoals=request.auto_enqueue_subgoals,
                max_tasks_per_day=request.max_tasks_per_day,
                checkpoints=(),
            )
            envelope["standing_contracts"] = [
                *[item.model_dump(mode="json") for item in existing],
                contract.model_dump(mode="json"),
            ]
            _save_goal_envelope(goal, envelope)
            db.add(goal)
            db.add(
                AuditEvent(
                    actor=principal_id,
                    event_type="standing_goal_created",
                    tool_name="standing_goal_contract",
                    summary=f"Created standing goal contract '{contract.contract_id}'",
                    details_json=json.dumps(
                        {
                            "contract_id": contract.contract_id,
                            "goal_id": goal.id,
                            "gate_count": len(contract.exit_gates),
                            "max_iterations": contract.max_iterations,
                            "max_wall_clock_seconds": contract.max_wall_clock_seconds,
                        },
                        sort_keys=True,
                    ),
                )
            )
            return contract

    async def list_contracts(
        self,
        *,
        operator: AuthenticatedOperator,
        goal_id: str | None = None,
    ) -> list[StandingGoalContract]:
        principal_id = operator.principal.principal_id
        session_id = operator.session_id
        async with database.get_session() as db:
            stmt = select(Goal).where(
                col(Goal.owner_principal_id) == principal_id,
                col(Goal.owner_session_id) == session_id,
            )
            if goal_id is not None:
                stmt = stmt.where(col(Goal.id) == goal_id)
            goals = (await db.execute(stmt)).scalars().all()
            found: list[StandingGoalContract] = []
            for goal in goals:
                if not getattr(goal, "goal_programmes_json", None):
                    continue
                envelope = _load_goal_envelope(goal)
                for contract in _parse_contracts_from_envelope(envelope):
                    if contract.owner_principal_id == principal_id and contract.owner_session_id == session_id:
                        found.append(contract)
            return found

    async def _find_owned_contract(
        self,
        db: Any,
        *,
        operator: AuthenticatedOperator,
        contract_id: str,
    ) -> tuple[Goal, dict[str, Any], list[StandingGoalContract], int]:
        """Lookup a contract strictly within the operator's owned goals (404 on foreign IDs)."""
        principal_id = operator.principal.principal_id
        session_id = operator.session_id
        goals = (
            await db.execute(
                select(Goal).where(
                    col(Goal.owner_principal_id) == principal_id,
                    col(Goal.owner_session_id) == session_id,
                )
            )
        ).scalars().all()
        for goal in goals:
            if not getattr(goal, "goal_programmes_json", None):
                continue
            try:
                envelope = _load_goal_envelope(goal)
                contracts = _parse_contracts_from_envelope(envelope)
            except StandingGoalError:
                continue
            for idx, contract in enumerate(contracts):
                if (
                    contract.contract_id == contract_id
                    and contract.owner_principal_id == principal_id
                    and contract.owner_session_id == session_id
                ):
                    return goal, envelope, contracts, idx
        raise StandingGoalError(
            "standing_goal_not_found",
            f"Standing goal contract '{contract_id}' not found",
            status_code=404,
        )

    async def get_contract(
        self,
        *,
        operator: AuthenticatedOperator,
        contract_id: str,
    ) -> StandingGoalContract:
        async with database.get_session() as db:
            _goal, _envelope, contracts, idx = await self._find_owned_contract(
                db,
                operator=operator,
                contract_id=contract_id,
            )
            return contracts[idx]

    async def evaluate_iteration(
        self,
        *,
        operator: AuthenticatedOperator,
        contract_id: str,
        note: str = "",
        workspace_root: Path | None = None,
        command_runner: SandboxedCommandRunner | None = None,
        passive_poll: bool = False,
    ) -> tuple[StandingGoalContract, StandingGoalIterationRecord]:
        cleaned_note = _reject_control_chars(note.strip(), field_name="note") if note else ""
        contract = await self.get_contract(operator=operator, contract_id=contract_id)
        if contract.status is not StandingGoalStatus.ACTIVE:
            raise StandingGoalError(
                "standing_goal_not_active",
                f"Cannot evaluate standing goal in status '{contract.status.value}'",
                status_code=409,
            )

        now = self._now()
        started_at = _aware_utc(contract.started_at or contract.created_at or now)
        elapsed_seconds = round(max(0.0, (now - started_at).total_seconds()), 6)

        # Check wall-clock and iteration budgets before evaluating gates.
        budget_reason: str | None = None
        if elapsed_seconds >= float(contract.max_wall_clock_seconds):
            budget_reason = "wall_clock_budget_exhausted"
        elif contract.iteration_count >= contract.max_iterations:
            budget_reason = "iteration_budget_exhausted"

        gate_results: list[ExitGateEvaluation] = []
        observed_gate_digest: str | None = contract.last_observed_gate_digest
        unchanged_passive = False
        if budget_reason is None:
            resolved_root = self._workspace_root(workspace_root)
            runner = command_runner or self._default_command_runner
            for gate in contract.exit_gates:
                evaluation = await evaluate_exit_gate(
                    gate,
                    workspace_root=resolved_root,
                    owner_principal_id=operator.principal.principal_id,
                    command_runner=runner,
                )
                gate_results.append(evaluation)
            all_passed = bool(gate_results) and all(item.passed for item in gate_results)
            observed_gate_digest = _canonical_digest(
                [item.model_dump(mode="json") for item in gate_results]
            )
            unchanged_passive = bool(
                passive_poll
                and not all_passed
                and contract.last_observed_gate_digest is not None
                and observed_gate_digest == contract.last_observed_gate_digest
            )
            if unchanged_passive:
                next_iteration = contract.iteration_count
                next_status = StandingGoalStatus.ACTIVE
            else:
                next_iteration = contract.iteration_count + 1
                if all_passed:
                    next_status = StandingGoalStatus.COMPLETED
                elif next_iteration >= contract.max_iterations:
                    next_status = StandingGoalStatus.BUDGET_EXHAUSTED
                else:
                    next_status = StandingGoalStatus.ACTIVE
        else:
            all_passed = False
            next_iteration = contract.iteration_count
            next_status = StandingGoalStatus.BUDGET_EXHAUSTED

        checkpoint_payload = {
            "contract_id": contract.contract_id,
            "iteration": next_iteration,
            "recorded_at": now.isoformat(),
            "elapsed_seconds": elapsed_seconds,
            "all_gates_passed": all_passed,
            "gate_results": [item.model_dump(mode="json") for item in gate_results],
            "status_after": next_status.value,
            "note": cleaned_note or (budget_reason or ("unchanged_passive_poll" if unchanged_passive else "")),
        }
        record = StandingGoalIterationRecord(
            iteration=next_iteration,
            recorded_at=now,
            elapsed_seconds=elapsed_seconds,
            all_gates_passed=all_passed,
            gate_results=tuple(gate_results),
            status_after=next_status,
            note=cleaned_note or (budget_reason or ("unchanged_passive_poll" if unchanged_passive else "")),
            checkpoint_digest=_canonical_digest(checkpoint_payload),
        )

        if unchanged_passive:
            return contract, record

        async with database.get_session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            goal, envelope, contracts, idx = await self._find_owned_contract(
                db,
                operator=operator,
                contract_id=contract_id,
            )
            current = contracts[idx]
            if current.revision != contract.revision or current.status is not StandingGoalStatus.ACTIVE:
                raise StandingGoalError(
                    "standing_goal_revision_conflict",
                    "Standing goal changed concurrently during evaluation",
                    status_code=409,
                )
            updated = current.model_copy(
                update={
                    "status": next_status,
                    "iteration_count": next_iteration,
                    "updated_at": now,
                    "revision": current.revision + 1,
                    "last_observed_gate_digest": observed_gate_digest,
                    "checkpoints": (*current.checkpoints, record),
                }
            )
            contracts[idx] = updated
            envelope["standing_contracts"] = [item.model_dump(mode="json") for item in contracts]
            _save_goal_envelope(goal, envelope)
            db.add(goal)
            event_type = (
                "standing_goal_completed"
                if next_status is StandingGoalStatus.COMPLETED
                else "standing_goal_budget_exhausted"
                if next_status is StandingGoalStatus.BUDGET_EXHAUSTED
                else "standing_goal_iteration"
            )
            db.add(
                AuditEvent(
                    actor=operator.principal.principal_id,
                    event_type=event_type,
                    tool_name="standing_goal_contract",
                    summary=f"Standing goal '{contract_id}' iteration {next_iteration} -> {next_status.value}",
                    details_json=json.dumps(
                        {
                            "contract_id": contract_id,
                            "goal_id": goal.id,
                            "iteration": next_iteration,
                            "status_after": next_status.value,
                            "all_gates_passed": all_passed,
                            "checkpoint_digest": record.checkpoint_digest,
                            "budget_reason": budget_reason,
                        },
                        sort_keys=True,
                    ),
                )
            )
            return updated, record

    async def transition_status(
        self,
        *,
        operator: AuthenticatedOperator,
        contract_id: str,
        target_status: StandingGoalStatus,
        reason: str = "",
    ) -> StandingGoalContract:
        if target_status not in {
            StandingGoalStatus.PAUSED,
            StandingGoalStatus.ACTIVE,
            StandingGoalStatus.CANCELLED,
            StandingGoalStatus.FAILED,
        }:
            raise StandingGoalError("standing_goal_invalid_transition", "Unsupported control target", status_code=422)
        now = self._now()
        cleaned_reason = _reject_control_chars(reason.strip(), field_name="reason") if reason else ""
        async with database.get_session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            goal, envelope, contracts, idx = await self._find_owned_contract(
                db,
                operator=operator,
                contract_id=contract_id,
            )
            current = contracts[idx]
            if current.status in TERMINAL_STANDING_GOAL_STATUSES:
                raise StandingGoalError(
                    "standing_goal_terminal",
                    f"Standing goal is already terminal ({current.status.value})",
                    status_code=409,
                )
            if target_status is StandingGoalStatus.PAUSED and current.status is not StandingGoalStatus.ACTIVE:
                raise StandingGoalError("standing_goal_not_active", "Only active contracts can be paused", status_code=409)
            if target_status is StandingGoalStatus.ACTIVE:
                if current.status is not StandingGoalStatus.PAUSED:
                    raise StandingGoalError(
                        "standing_goal_not_paused",
                        "Only paused contracts can be resumed",
                        status_code=409,
                    )
                started_at = _aware_utc(current.started_at or current.created_at or now)
                elapsed = max(0.0, (now - started_at).total_seconds())
                if elapsed >= float(current.max_wall_clock_seconds) or current.iteration_count >= current.max_iterations:
                    raise StandingGoalError(
                        "standing_goal_budget_exhausted",
                        "Cannot resume a standing goal whose budget is exhausted",
                        status_code=409,
                    )

            updated = current.model_copy(
                update={
                    "status": target_status,
                    "updated_at": now,
                    "revision": current.revision + 1,
                }
            )
            contracts[idx] = updated
            envelope["standing_contracts"] = [item.model_dump(mode="json") for item in contracts]
            _save_goal_envelope(goal, envelope)
            db.add(goal)
            db.add(
                AuditEvent(
                    actor=operator.principal.principal_id,
                    event_type=f"standing_goal_{target_status.value}",
                    tool_name="standing_goal_contract",
                    summary=f"Standing goal '{contract_id}' transitioned to {target_status.value}",
                    details_json=json.dumps(
                        {
                            "contract_id": contract_id,
                            "goal_id": goal.id,
                            "previous_status": current.status.value,
                            "new_status": target_status.value,
                            "reason": cleaned_reason,
                        },
                        sort_keys=True,
                    ),
                )
            )
            return updated

    async def evaluate_due_contracts(
        self,
        *,
        now: datetime | None = None,
        workspace_root: Path | None = None,
        command_runner: SandboxedCommandRunner | None = None,
        max_contracts_per_session: int = MAX_STANDING_CONTRACTS_PER_GOAL,
        counts: dict[str, int] | None = None,
    ) -> dict[str, int]:
        """Evaluate active standing goal contracts for all active operator sessions.

        Uses ``list_active_operator_sessions(now)`` so revoked, replaced,
        tombstoned, or expired sessions are never evaluated. Wraps each
        evaluation in ``with fenced_step():`` so stale scheduler epochs cannot
        commit writes. Re-raises ``LifecycleBlocked`` / ``LifecycleFenced`` so
        the scheduler records a visible block. Never performs model inference.
        """
        effective_now = _aware_utc(now) if now is not None else self._now()
        bound = max(1, int(max_contracts_per_session))
        active_sessions = await list_active_operator_sessions(effective_now)
        if counts is None:
            counts = {
                "sessions_checked": 0,
                "contracts_checked": 0,
                "completed_count": 0,
                "exhausted_count": 0,
                "failed_contracts": 0,
            }
        if not active_sessions:
            return counts

        log = logging.getLogger(__name__)
        for session_id, principal_id, identity_id in active_sessions:
            operator = AuthenticatedOperator(
                session_id=session_id,
                principal=TrustPrincipal(
                    principal_id=principal_id,
                    principal_type=PrincipalType.OPERATOR,
                    grants=(),
                ),
                idle_expires_at=effective_now,
                absolute_expires_at=effective_now,
                operator_identity_id=identity_id,
            )
            counts["sessions_checked"] += 1
            try:
                contracts = await self.list_contracts(operator=operator)
                active_contracts = [
                    contract for contract in contracts if contract.status is StandingGoalStatus.ACTIVE
                ][:bound]
                for contract in active_contracts:
                    try:
                        if current_tick() is not None:
                            async with database.get_session() as fence_db:
                                await assert_tick_fence(fence_db)
                        with fenced_step():
                            updated, _record = await self.evaluate_iteration(
                                operator=operator,
                                contract_id=contract.contract_id,
                                note="",
                                workspace_root=workspace_root,
                                command_runner=command_runner,
                                passive_poll=True,
                            )
                            if (
                                updated.status is StandingGoalStatus.ACTIVE
                                and updated.auto_enqueue_subgoals
                            ):
                                await self._maybe_enqueue_next_subgoal(
                                    operator=operator,
                                    contract=updated,
                                    now=effective_now,
                                )
                        counts["contracts_checked"] += 1
                        if updated.status is StandingGoalStatus.COMPLETED:
                            counts["completed_count"] += 1
                        elif updated.status is StandingGoalStatus.BUDGET_EXHAUSTED:
                            counts["exhausted_count"] += 1
                    except LifecycleBlocked:
                        raise
                    except Exception:
                        counts["failed_contracts"] += 1
                        log.exception(
                            "standing_goal_driver evaluation failed for contract_id=%s session_id=%s",
                            contract.contract_id,
                            session_id,
                        )
            except LifecycleBlocked:
                raise
            except Exception:
                counts["failed_contracts"] += 1
                log.exception(
                    "standing_goal_driver failed loading contracts for session_id=%s",
                    session_id,
                )
        return counts

    async def _maybe_enqueue_next_subgoal(
        self,
        *,
        operator: AuthenticatedOperator,
        contract: StandingGoalContract,
        now: datetime,
    ) -> str | None:
        """Enqueue one bounded WorkBoard task for the next pending subgoal when opted in."""
        from src.work_board.contracts import WorkBoardOwner, WorkBoardTaskCreate
        from src.work_board.repository import WorkBoardRepository

        target_index = next(
            (
                idx
                for idx, subgoal in enumerate(contract.subgoals)
                if subgoal.status is StandingSubgoalStatus.PENDING and not subgoal.linked_task_id
            ),
            None,
        )
        if target_index is None:
            return None
        subgoal = contract.subgoals[target_index]
        scope = f"standing-goal:{contract.contract_id}"
        day_start = _aware_utc(now).replace(hour=0, minute=0, second=0, microsecond=0)
        day_key = day_start.strftime("%Y-%m-%d")

        async with database.get_session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            goal, envelope, contracts, c_idx = await self._find_owned_contract(
                db,
                operator=operator,
                contract_id=contract.contract_id,
            )
            current = contracts[c_idx]
            if current.status is not StandingGoalStatus.ACTIVE or not current.auto_enqueue_subgoals:
                return None

            existing_tasks = (
                await db.execute(
                    select(WorkBoardTask).where(
                        col(WorkBoardTask.owner_principal_id) == operator.principal.principal_id,
                        col(WorkBoardTask.idempotency_scope) == scope,
                    )
                )
            ).scalars().all()
            created_today = 0
            for existing in existing_tasks:
                created_at = existing.created_at
                if created_at is not None and _aware_utc(created_at) >= day_start:
                    created_today += 1
            if created_today >= current.max_tasks_per_day:
                return None

            owner = WorkBoardOwner(
                principal_id=operator.principal.principal_id,
                session_id=operator.session_id,
            )
            task_request = WorkBoardTaskCreate(
                title=subgoal.title[:200],
                body=(
                    (subgoal.description + "\n\n" if subgoal.description else "")
                    + f"Enqueued from standing goal contract {current.contract_id} "
                    f"(subgoal={subgoal.subgoal_id})."
                ),
                goal_id=current.goal_id,
                goal_revision=int(goal.revision or 1),
                status=WorkBoardStatus.triage,
                idempotency_scope=scope,
                idempotency_key=f"{subgoal.subgoal_id}:{day_key}",
            )
            mutation = await WorkBoardRepository().create_task(db, owner, task_request)
            new_task_id = mutation.task.task_id
            updated_subgoals = list(current.subgoals)
            updated_subgoals[target_index] = subgoal.model_copy(
                update={
                    "status": StandingSubgoalStatus.IN_PROGRESS,
                    "linked_task_id": new_task_id,
                }
            )
            contracts[c_idx] = current.model_copy(
                update={
                    "subgoals": tuple(updated_subgoals),
                    "updated_at": _aware_utc(now),
                    "revision": current.revision + 1,
                }
            )
            envelope["standing_contracts"] = [item.model_dump(mode="json") for item in contracts]
            _save_goal_envelope(goal, envelope)
            db.add(goal)
            db.add(
                AuditEvent(
                    actor=operator.principal.principal_id,
                    event_type="standing_goal_subgoal_enqueued",
                    tool_name="standing_goal_contract",
                    summary=f"Enqueued triage task for subgoal '{subgoal.subgoal_id}'",
                    details_json=json.dumps(
                        {
                            "contract_id": current.contract_id,
                            "subgoal_id": subgoal.subgoal_id,
                            "task_id": new_task_id,
                            "day": day_key,
                        },
                        sort_keys=True,
                    ),
                )
            )
            return new_task_id


standing_goal_service = StandingGoalContractService()

__all__ = [
    "ALLOWED_CHECK_BINARIES",
    "CommandGateResult",
    "DeterministicExitGate",
    "ExitGateEvaluation",
    "ExitGateKind",
    "MAX_COMMAND_OUTPUT_BYTES",
    "MAX_EXIT_GATE_READ_BYTES",
    "MAX_STANDING_CONTRACTS_PER_GOAL",
    "MAX_STANDING_ITERATIONS",
    "PolicyGatedSubprocessRunner",
    "SandboxedCommandRunner",
    "StandingGoalContract",
    "StandingGoalContractService",
    "StandingGoalControlRequest",
    "StandingGoalCreateRequest",
    "StandingGoalError",
    "StandingGoalEvaluateRequest",
    "StandingGoalIterationRecord",
    "StandingGoalStatus",
    "StandingSubgoal",
    "StandingSubgoalStatus",
    "TERMINAL_STANDING_GOAL_STATUSES",
    "evaluate_exit_gate",
    "standing_goal_service",
]

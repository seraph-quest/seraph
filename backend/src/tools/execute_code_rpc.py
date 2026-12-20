"""Fail-closed OS-sandboxed Unix-socket RPC bridge for ``execute_code`` v2 (#1684).

Runs user Python code inside REAL OS-level isolation (macOS ``/usr/bin/sandbox-exec``
or Linux ``bubblewrap``) with an empty environment (zero host environment variables,
zero credentials), zero IP network access, read-only runtime mounts, and a single
literal ``0o600`` ``AF_UNIX`` RPC socket inside a private ``0o700`` temp directory.
Fails closed if OS isolation cannot be established — never falls back to bare host
``Popen``.

Every RPC tool call crosses Seraph's real policy and capability-authority gate:
- Closed read-only native tool allowlist (plus explicit caller-injected tools)
  executes only under active, unrevoked operator authority grants.
- Mutating or approval-required tools are NEVER executed silently inside
  ``execute_code``; requesting one (or submitting ``propose_batch``) records
  secret-scrubbed pending-approval proposals, immediately kills/reaps the child,
  and returns a batched pending-approval summary to the caller.
- Non-blocking selector I/O buffers all socket reads and writes with stall
  timeouts so a slow or non-reading child can never deadlock the broker.
- Per-run CSPRNG RPC auth token is delivered exclusively over an inherited stdin
  pipe (never written to disk, never placed in ``os.environ``).
"""
from __future__ import annotations

import errno
import hmac
import json
import logging
import os
import re
import secrets
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.audit.formatting import redact_for_audit
from src.auth.cancellation import assert_runtime_not_revoked
from src.execution import process_seatbelt
from src.execution.process_reap import kill_then_reap
from src.execution.repo_isolation import IsolationRuntime, _under_usr
from src.native_tools.registry import canonical_tool_name, get_tool_metadata
from src.tools.approval import require_capability_authority
from src.tools.policy import (
    get_current_tool_policy_mode,
    get_tool_approval_behavior,
    get_tool_execution_boundaries,
    get_tool_risk_level,
    is_tool_allowed,
)
from src.tools.sensitive_arguments import looks_secret_bearing

logger = logging.getLogger(__name__)

DEFAULT_MAX_RPC_CALLS = 32
MAX_RPC_MESSAGE_BYTES = 256 * 1024  # 256 KiB per framed newline-JSON message
MAX_STDOUT_BYTES = 64 * 1024  # 64 KiB bounded stdout returned to LLM
MAX_STDERR_BYTES = 16 * 1024  # 16 KiB bounded stderr
DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_TIMEOUT_SECONDS = 120.0
MIN_TIMEOUT_SECONDS = 0.1
MAX_CONCURRENT_RPC_CLIENTS = 8
MAX_UNIX_SOCKET_PATH_BYTES = 100
_CLIENT_WRITE_STALL_SECONDS = 2.0
_MAX_BATCH_PROPOSALS = 16
_MAX_LIST_TOOLS_CALLS = 16
_PIPE_READ_CHUNK_BYTES = 8192
_CHILD_MEMORY_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB RLIMIT_AS on Linux
_CHILD_MAX_PROCESSES = 16

# Closed read-only native tool allowlist for execute_code v2.
# Note: host-side str.format_map tools (`fill_template`) are intentionally
# excluded to prevent format-width memory amplification on the host process.
CLOSED_READ_ONLY_RPC_ALLOWLIST: frozenset[str] = frozenset(
    {
        "memory_search",
        "routine_list",
        "source_watch_list",
        "governed_schedule_list",
        "screen_artifact_list",
        "document_build_list",
    }
)

_MUTATING_BOUNDARY_TOKENS: tuple[str, ...] = (
    "write",
    "mutation",
    "mutate",
    "send",
    "proposal",
    "secret_management",
    "secret_injection",
    "secret_ref_migration",
    "sandbox_execution",
    "process_execution",
    "process_management",
    "background_execution",
    "delegation",
)

_INLINE_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{12,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"\b(?:vault|secret)://[^\s\"'<>]+"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"),
)


class RpcPolicyDecision(StrEnum):
    """Structured policy outcome for a single RPC tool invocation."""

    ALLOWED = "allowed"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    CAP_EXCEEDED = "cap_exceeded"
    AUTHORITY_UNAVAILABLE = "authority_unavailable"
    PROTOCOL_ERROR = "protocol_error"
    TOOL_ERROR = "tool_error"


class ExecuteCodeStatus(StrEnum):
    """Terminal execution state of one ``ExecuteCodeRpcBroker`` run."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    APPROVAL_REQUIRED = "approval_required"
    POLICY_DENIED = "policy_denied"


class RpcToolCategory(StrEnum):
    """Classification for tools registered with the RPC broker."""

    READ_ONLY = "read_only"
    TRANSFORM = "transform"
    MUTATING = "mutating"


class RpcOperation(StrEnum):
    """Supported framed RPC request operations."""

    CALL = "call"
    LIST_TOOLS = "list_tools"
    PROPOSE_BATCH = "propose_batch"


class SandboxIsolationUnavailable(RuntimeError):
    """Raised when OS-level isolation for ``execute_code`` v2 cannot be provided."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        message = (
            f"sandbox_isolation_unavailable:{reason}"
            if not detail
            else f"sandbox_isolation_unavailable:{reason} ({detail})"
        )
        super().__init__(message)


@dataclass(frozen=True)
class RpcToolSpec:
    """Explicit tool descriptor for caller-injected governed or test tools."""

    name: str
    handler: Callable[..., Any]
    category: RpcToolCategory = RpcToolCategory.READ_ONLY
    requires_approval: bool = False
    risk_level: str = "low"
    description: str = ""


@dataclass(frozen=True)
class ExecuteCodeRpcConfig:
    """Bounded runtime limits and policy flags for one RPC execution."""

    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_rpc_calls: int = DEFAULT_MAX_RPC_CALLS
    max_message_bytes: int = MAX_RPC_MESSAGE_BYTES
    max_stdout_bytes: int = MAX_STDOUT_BYTES
    max_stderr_bytes: int = MAX_STDERR_BYTES
    require_operator_grants: bool = True
    halt_on_approval_required: bool = True
    allowed_native_tools: frozenset[str] = CLOSED_READ_ONLY_RPC_ALLOWLIST

    def __post_init__(self) -> None:
        if isinstance(self.timeout_seconds, bool) or not (
            MIN_TIMEOUT_SECONDS <= self.timeout_seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise ValueError(
                f"timeout_seconds must be between {MIN_TIMEOUT_SECONDS} and {MAX_TIMEOUT_SECONDS}."
            )
        if self.max_rpc_calls < 0 or self.max_rpc_calls > 128:
            raise ValueError("max_rpc_calls must be between 0 and 128.")
        if self.max_message_bytes < 256 or self.max_message_bytes > MAX_RPC_MESSAGE_BYTES:
            raise ValueError(
                f"max_message_bytes must be between 256 and {MAX_RPC_MESSAGE_BYTES}."
            )
        if self.max_stdout_bytes < 1 or self.max_stdout_bytes > MAX_STDOUT_BYTES:
            raise ValueError(f"max_stdout_bytes must be between 1 and {MAX_STDOUT_BYTES}.")
        if self.max_stderr_bytes < 1 or self.max_stderr_bytes > MAX_STDERR_BYTES:
            raise ValueError(f"max_stderr_bytes must be between 1 and {MAX_STDERR_BYTES}.")


@dataclass(frozen=True)
class RpcCallRecord:
    """Audit record of one RPC call handled by the broker."""

    call_index: int
    tool_name: str
    decision: RpcPolicyDecision
    reason: str | None = None


@dataclass(frozen=True)
class PendingApprovalProposal:
    """One secret-scrubbed mutating tool call captured for operator approval."""

    tool_name: str
    arguments: dict[str, Any]
    risk_level: str
    reason: str
    call_index: int

    def to_payload(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "risk_level": self.risk_level,
            "reason": self.reason,
            "call_index": self.call_index,
        }


@dataclass(frozen=True)
class ExecuteCodeRpcResult:
    """Structured outcome of an ``execute_code`` v2 RPC execution."""

    status: ExecuteCodeStatus
    exit_code: int | None
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    rpc_calls_total: int
    rpc_calls_allowed: int
    rpc_calls_denied: int
    rpc_records: tuple[RpcCallRecord, ...]
    pending_approvals: tuple[PendingApprovalProposal, ...]
    halted_reason: str | None = None
    error: str | None = None

    def approval_batch_summary(self) -> dict[str, Any]:
        return {
            "status": ExecuteCodeStatus.APPROVAL_REQUIRED.value,
            "decision": RpcPolicyDecision.APPROVAL_REQUIRED.value,
            "halted": True,
            "halted_reason": self.halted_reason or "mutating_tool_requires_approval",
            "rpc_calls_executed": self.rpc_calls_allowed,
            "pending_approval_count": len(self.pending_approvals),
            "pending_approvals": [item.to_payload() for item in self.pending_approvals],
        }


def _resolve_native_tool(canonical_name: str) -> Callable[..., Any] | None:
    """Resolve one allowlisted native read-only tool lazily."""
    if canonical_name == "memory_search":
        from src.tools.memory_tools import memory_search

        return memory_search
    if canonical_name == "routine_list":
        from src.tools.routine_tools import routine_list

        return routine_list
    if canonical_name == "source_watch_list":
        from src.tools.routine_tools import source_watch_list

        return source_watch_list
    if canonical_name == "governed_schedule_list":
        from src.tools.routine_tools import governed_schedule_list

        return governed_schedule_list
    if canonical_name == "screen_artifact_list":
        from src.tools.artifact_tools import screen_artifact_list

        return screen_artifact_list
    if canonical_name == "document_build_list":
        from src.tools.artifact_tools import document_build_list

        return document_build_list
    return None


def _is_native_mutating_or_approval_tool(canonical_name: str) -> tuple[bool, str, str]:
    """Return ``(requires_approval, risk_level, reason)`` for a native tool."""
    metadata = get_tool_metadata(canonical_name)
    if metadata is None:
        return False, "high", "unknown_tool"

    risk_level = get_tool_risk_level(canonical_name)
    approval_behavior = get_tool_approval_behavior(canonical_name)
    boundaries = get_tool_execution_boundaries(canonical_name)

    if approval_behavior in {"always", "high_risk_mode"}:
        return True, risk_level, f"approval_behavior:{approval_behavior}"
    if risk_level in {"high", "medium"}:
        return True, risk_level, f"risk_level:{risk_level}"
    for boundary in boundaries:
        lowered = boundary.lower()
        if any(token in lowered for token in _MUTATING_BOUNDARY_TOKENS):
            return True, risk_level, f"mutating_boundary:{boundary}"
    if canonical_name in {"manage_scheduled_job", "propose_capability_evolution"}:
        return True, risk_level, "mutating_tool"
    return False, risk_level, "read_only"


def _create_private_run_dir() -> Path:
    """Create a short ``0o700`` private temp dir suitable for ``AF_UNIX`` sockets."""
    base_dir = "/tmp" if Path("/tmp").is_dir() and os.access("/tmp", os.W_OK | os.X_OK) else None
    raw_dir = tempfile.mkdtemp(prefix="srpc-", dir=base_dir)
    fd = os.open(raw_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise PermissionError(f"failed to verify private RPC directory: {raw_dir}")
        os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        shutil.rmtree(raw_dir, ignore_errors=True)
        raise
    else:
        os.close(fd)
    return Path(os.path.realpath(raw_dir))


def _write_private_file(path: Path, content: str, mode: int = 0o400) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, content.encode("utf-8"))
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _kill_process_group_sender(process: subprocess.Popen[bytes]) -> Callable[[int], bool]:
    def _send(signum: int) -> bool:
        try:
            os.killpg(process.pid, signum)
            return True
        except ProcessLookupError:
            return False
        except OSError:
            try:
                process.send_signal(signum)
                return True
            except ProcessLookupError:
                return False

    return _send


def _build_macos_rpc_seatbelt_profile(
    *,
    runtime: IsolationRuntime,
    lib_dir: Path,
    runner_path: Path,
    code_path: Path,
    socket_path: Path,
) -> str:
    """Build a minimal fail-closed macOS SBPL profile for ``execute_code`` v2.

    Denies all host files outside read-only system/Python runtime + runner files
    as ENOENT, denies all IP network and process-fork, and allows ONLY connecting
    to the single literal ``rpc.sock`` Unix socket.
    """
    read_dirs: set[str] = set(process_seatbelt.SYSTEM_READ_SUBPATHS)
    read_files: set[str] = set(process_seatbelt.SYSTEM_READ_LITERALS)
    metadata: set[str] = set(process_seatbelt.SYSTEM_LINKS)

    extra_runtime = process_seatbelt.runtime_paths({}, runtime.interpreter)
    for item in (*runtime.read_only_paths, *extra_runtime, lib_dir, runner_path, code_path):
        path = Path(item)
        if path.is_dir() and not path.is_symlink():
            read_dirs.add(str(path))
            read_dirs.add(os.path.realpath(path))
        else:
            read_files.add(str(path))
            read_files.add(os.path.realpath(path))

    real_run_dir = os.path.realpath(socket_path.parent)
    real_socket = os.path.join(real_run_dir, socket_path.name)
    run_dir_literal = process_seatbelt._sbpl_string(real_run_dir)
    socket_literal = process_seatbelt._sbpl_string(real_socket)

    for raw_path in [*read_dirs, *read_files, real_socket]:
        metadata.update(process_seatbelt._ancestors(Path(raw_path)))
    metadata -= read_dirs | read_files

    def _literals(paths: set[str] | tuple[str, ...]) -> str:
        return " ".join(f"(literal {process_seatbelt._sbpl_string(p)})" for p in sorted(paths))

    def _subpaths(paths: set[str]) -> str:
        return " ".join(f"(subpath {process_seatbelt._sbpl_string(p)})" for p in sorted(paths))

    lines = [
        "(version 1)",
        "(deny default)",
        "(deny file* (with errno ENOENT))",
        "(deny network*)",
        f"(allow process-exec {_subpaths(read_dirs)} {_literals(read_files)})",
        "(allow signal (target self))",
        "(deny process-info*)",
        "(allow process-info* (target self))",
        "(deny syscall-unix (syscall-number SYS_fsgetpath SYS_fsgetpath_ext SYS_openbyid_np SYS_gethostuuid))",
        "(deny syscall-unix (syscall-number SYS_getattrlist SYS_getattrlistat) (with errno ENOTSUP))",
        "(deny iokit-get-properties)",
        "(allow sysctl-read "
        + " ".join(
            [
                *(f'(sysctl-name "{name}")' for name in process_seatbelt.SYSCTL_NAMES),
                *(f'(sysctl-name-prefix "{prefix}")' for prefix in process_seatbelt.SYSCTL_PREFIXES),
            ]
        )
        + ")",
        '(allow file-read-data file-read-metadata (literal "/"))',
        f"(allow file-read-data (literal {run_dir_literal}))",
        f"(allow file-read-metadata {_literals(metadata)} (literal {socket_literal}))",
        f"(allow file-read* {_subpaths(read_dirs)} {_literals(read_files)})",
        f'(allow file-read* {_literals((*process_seatbelt.DEVICE_READ, *process_seatbelt.DEVICE_READ_WRITE, *process_seatbelt.DEVICE_STDIO))} (subpath "/dev/fd"))',
        f'(allow file-write-data {_literals((*process_seatbelt.DEVICE_READ_WRITE, *process_seatbelt.DEVICE_STDIO))} (subpath "/dev/fd"))',
        f"(allow network-outbound (remote unix-socket (literal {socket_literal})))",
    ]
    return "\n".join(lines) + "\n"


def _build_linux_rpc_bwrap_argv(
    python_argv: list[str],
    *,
    runtime: IsolationRuntime,
    run_dir: Path,
    lib_dir: Path,
    runner_path: Path,
    code_path: Path,
    socket_path: Path,
) -> list[str]:
    """Build a fail-closed Linux ``bubblewrap`` invocation for ``execute_code`` v2."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise SandboxIsolationUnavailable("bwrap_missing", "Linux execute_code RPC requires bubblewrap (bwrap)")
    bwrap_path = str(Path(bwrap).resolve())
    command: list[str] = [
        bwrap_path,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--ro-bind",
        "/usr",
        "/usr",
    ]
    for name in ("bin", "sbin", "lib", "lib64", "lib32"):
        link_path = Path("/" + name)
        if link_path.is_symlink() and os.readlink(link_path).lstrip("/").startswith("usr/"):
            command += ["--symlink", os.readlink(link_path).lstrip("/"), "/" + name]
    command += [
        "--ro-bind",
        "/etc",
        "/etc",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    seen: set[Path] = set()
    for path in sorted(set(runtime.read_only_paths), key=lambda item: len(item.parts)):
        abs_path = Path(os.path.normpath(path.absolute()))
        if _under_usr(abs_path) or abs_path in seen:
            continue
        seen.add(abs_path)
        if abs_path.is_symlink():
            command += ["--symlink", os.readlink(abs_path), str(abs_path)]
        else:
            command += ["--ro-bind", str(abs_path), str(abs_path)]

    # Bind ONLY the read-only runner/code/lib paths and the single literal socket file.
    command += [
        "--dir",
        str(run_dir),
        "--ro-bind",
        str(lib_dir),
        str(lib_dir),
        "--ro-bind",
        str(runner_path),
        str(runner_path),
        "--ro-bind",
        str(code_path),
        str(code_path),
        "--bind",
        str(socket_path),
        str(socket_path),
        "--chdir",
        str(run_dir),
        "--",
        *python_argv,
    ]
    return command


def _build_isolated_child_argv(
    *,
    run_dir: Path,
    lib_dir: Path,
    runner_path: Path,
    code_path: Path,
    socket_path: Path,
) -> list[str]:
    """Wrap the child Python command in real OS isolation (Seatbelt on macOS, bwrap on Linux)."""
    runtime = IsolationRuntime.for_python(sys.executable)
    python_argv = [str(runtime.interpreter), "-I", "-B", str(runner_path)]

    if sys.platform == "darwin":
        if not os.access(process_seatbelt.SANDBOX_EXEC, os.X_OK):
            raise SandboxIsolationUnavailable(
                "sandbox_exec_missing",
                f"macOS execute_code RPC requires {process_seatbelt.SANDBOX_EXEC}",
            )
        try:
            sbpl = _build_macos_rpc_seatbelt_profile(
                runtime=runtime,
                lib_dir=lib_dir,
                runner_path=runner_path,
                code_path=code_path,
                socket_path=socket_path,
            )
        except process_seatbelt.SeatbeltUnrepresentable as exc:
            raise SandboxIsolationUnavailable("path_unrepresentable", str(exc)) from None
        return [process_seatbelt.SANDBOX_EXEC, "-p", sbpl, *python_argv]

    if sys.platform == "linux":
        return _build_linux_rpc_bwrap_argv(
            python_argv,
            runtime=runtime,
            run_dir=run_dir,
            lib_dir=lib_dir,
            runner_path=runner_path,
            code_path=code_path,
            socket_path=socket_path,
        )

    raise SandboxIsolationUnavailable(
        "platform_unsupported",
        f"OS sandbox isolation is unsupported on {sys.platform}",
    )


_SERAPH_TOOLS_SOURCE = r'''"""Sandboxed client stub for Seraph's execute_code v2 Unix-socket RPC bridge."""
from __future__ import annotations

import json
import socket
from typing import Any

_SOCKET_PATH: str = ""
_RPC_TOKEN: str = ""
_MAX_MESSAGE_BYTES: int = 256 * 1024
_SEQ: int = 0


class SeraphRpcError(RuntimeError):
    """Raised when an RPC tool call is denied, capped, or fails."""

    def __init__(self, message: str, *, decision: str = "denied", tool: str = "") -> None:
        super().__init__(message)
        self.decision = decision
        self.tool = tool


class SeraphApprovalRequired(BaseException):
    """Halt signal raised when sandboxed code requests a mutating/approval tool."""

    def __init__(self, message: str, *, tool: str = "", decision: str = "approval_required") -> None:
        super().__init__(message)
        self.tool = tool
        self.decision = decision


def _configure(socket_path: str, token: str, max_message_bytes: int) -> None:
    global _SOCKET_PATH, _RPC_TOKEN, _MAX_MESSAGE_BYTES
    _SOCKET_PATH = socket_path
    _RPC_TOKEN = token
    _MAX_MESSAGE_BYTES = max_message_bytes


def _exchange(payload: dict[str, Any]) -> dict[str, Any]:
    global _SEQ
    if not _SOCKET_PATH or not _RPC_TOKEN:
        raise SeraphRpcError("seraph_tools RPC bridge is not configured", decision="protocol_error")
    _SEQ += 1
    req = dict(payload)
    req["id"] = f"rpc-{_SEQ}"
    req["token"] = _RPC_TOKEN
    encoded = (json.dumps(req, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if len(encoded) > _MAX_MESSAGE_BYTES:
        raise SeraphRpcError("rpc_message_exceeds_byte_limit", decision="protocol_error")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(_SOCKET_PATH)
        sock.sendall(encoded)
        chunks = bytearray()
        while True:
            chunk = sock.recv(8192)
            if not chunk:
                break
            chunks.extend(chunk)
            if len(chunks) > _MAX_MESSAGE_BYTES + 1:
                raise SeraphRpcError("rpc_response_exceeds_byte_limit", decision="protocol_error")
            if b"\n" in chunk:
                break
    finally:
        sock.close()

    line = bytes(chunks).split(b"\n", 1)[0]
    if not line:
        raise SeraphRpcError("empty RPC response from host broker", decision="protocol_error")
    resp = json.loads(line.decode("utf-8"))
    if not isinstance(resp, dict):
        raise SeraphRpcError("malformed RPC response from host broker", decision="protocol_error")
    if resp.get("halt") or resp.get("decision") == "approval_required":
        raise SeraphApprovalRequired(
            str(resp.get("error") or "Tool requires operator approval."),
            tool=str(resp.get("tool") or ""),
            decision=str(resp.get("decision") or "approval_required"),
        )
    return resp


def list_tools() -> list[str]:
    """Return the allowlisted read-only/transform tool names available via RPC."""
    resp = _exchange({"op": "list_tools"})
    if not resp.get("ok"):
        raise SeraphRpcError(str(resp.get("error") or "list_tools failed"), decision=str(resp.get("decision") or "denied"))
    tools = resp.get("result")
    return list(tools) if isinstance(tools, list) else []


def call(tool_name: str, arguments: dict[str, Any] | None = None, /, **kwargs: Any) -> Any:
    """Invoke one governed Seraph tool over the Unix-socket RPC bridge."""
    merged: dict[str, Any] = {}
    if arguments is not None:
        if not isinstance(arguments, dict):
            raise TypeError("arguments must be a dict")
        merged.update(arguments)
    merged.update(kwargs)
    resp = _exchange({"op": "call", "tool": str(tool_name), "arguments": merged})
    if not resp.get("ok"):
        raise SeraphRpcError(
            str(resp.get("error") or f"RPC tool '{tool_name}' denied"),
            decision=str(resp.get("decision") or "denied"),
            tool=str(tool_name),
        )
    return resp.get("result")


def propose_batch(calls: list[dict[str, Any]]) -> None:
    """Submit a batch of mutating tool proposals for operator approval and halt execution."""
    if not isinstance(calls, list) or not calls:
        raise ValueError("calls must be a non-empty list of {'tool': ..., 'arguments': {...}} objects")
    resp = _exchange({"op": "propose_batch", "calls": calls})
    if not resp.get("ok"):
        raise SeraphRpcError(
            str(resp.get("error") or "propose_batch denied"),
            decision=str(resp.get("decision") or "denied"),
        )


def __getattr__(name: str) -> Any:
    if name.startswith("_"):
        raise AttributeError(name)

    def _invoke(**kwargs: Any) -> Any:
        return call(name, **kwargs)

    _invoke.__name__ = name
    return _invoke
'''


_RUNNER_SOURCE = r'''"""Minimal OS-sandboxed runner for execute_code v2 child execution."""
from __future__ import annotations

import json
import os
import resource
import sys


def _set_limit_clamped(limit_id: int, requested: int) -> None:
    soft, hard = resource.getrlimit(limit_id)
    if hard == resource.RLIM_INFINITY:
        target = requested
    else:
        target = min(requested, hard)
    if soft != resource.RLIM_INFINITY:
        target = min(target, soft) if target > soft else target
    resource.setrlimit(limit_id, (target, hard))


def _apply_limits(cpu_seconds: int, memory_bytes: int, max_processes: int) -> None:
    _set_limit_clamped(resource.RLIMIT_CPU, max(1, cpu_seconds))
    _set_limit_clamped(resource.RLIMIT_FSIZE, 4 * 1024 * 1024)
    if sys.platform != "darwin" and hasattr(resource, "RLIMIT_AS"):
        _set_limit_clamped(resource.RLIMIT_AS, memory_bytes)
    if sys.platform != "darwin" and hasattr(resource, "RLIMIT_NPROC"):
        soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
        target = max(max_processes, soft) if soft != resource.RLIM_INFINITY else max_processes
        if hard != resource.RLIM_INFINITY:
            target = min(target, hard)
        resource.setrlimit(resource.RLIMIT_NPROC, (target, hard))


def main() -> int:
    # Read per-run bootstrap config exclusively from inherited stdin pipe (never disk).
    raw_line = sys.stdin.readline()
    if not raw_line:
        sys.stderr.write("missing RPC bootstrap config on stdin\n")
        return 2
    config = json.loads(raw_line)
    # Detach stdin to /dev/null before running untrusted user code.
    devnull_fd = os.open("/dev/null", os.O_RDONLY)
    try:
        os.dup2(devnull_fd, 0)
    finally:
        os.close(devnull_fd)

    lib_dir = config["lib_dir"]
    code_path = config["code_path"]
    socket_path = config["socket_path"]
    token = config["token"]
    max_message_bytes = int(config["max_message_bytes"])
    cpu_seconds = int(config["cpu_seconds"])
    memory_bytes = int(config["memory_bytes"])
    max_processes = int(config["max_processes"])

    with open(code_path, "r", encoding="utf-8") as handle:
        source = handle.read()

    sys.path.insert(0, lib_dir)
    import seraph_tools  # type: ignore[import-not-found]

    seraph_tools._configure(socket_path, token, max_message_bytes)
    try:
        sys.path.remove(lib_dir)
    except ValueError:
        pass

    sys.argv = ["<execute_code>"]
    os.environ.clear()
    _apply_limits(cpu_seconds, memory_bytes, max_processes)

    user_globals: dict[str, object] = {
        "__name__": "__main__",
        "__file__": "<execute_code>",
    }
    try:
        exec(compile(source, "<execute_code>", "exec"), user_globals)
    except seraph_tools.SeraphApprovalRequired:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


@dataclass
class _ClientConn:
    sock: socket.socket
    read_buf: bytearray
    write_buf: bytearray
    write_started_at: float | None = None
    close_after_write: bool = False


class ExecuteCodeRpcBroker:
    """Fail-closed OS-sandboxed Unix-domain socket RPC broker for ``execute_code`` v2."""

    def __init__(
        self,
        *,
        config: ExecuteCodeRpcConfig | None = None,
        extra_tools: Mapping[str, RpcToolSpec] | None = None,
    ) -> None:
        self._config = config or ExecuteCodeRpcConfig()
        self._extra_tools: dict[str, RpcToolSpec] = {
            canonical_tool_name(name): spec for name, spec in (extra_tools or {}).items()
        }

    @property
    def config(self) -> ExecuteCodeRpcConfig:
        return self._config

    def allowed_tool_names(self) -> tuple[str, ...]:
        """Return sorted tool names permitted to execute inside this broker."""
        names: set[str] = set(self._config.allowed_native_tools)
        for name, spec in self._extra_tools.items():
            if spec.category in {RpcToolCategory.READ_ONLY, RpcToolCategory.TRANSFORM} and not spec.requires_approval:
                names.add(name)
            else:
                names.discard(name)
        return tuple(sorted(names))

    def execute(self, code: str) -> ExecuteCodeRpcResult:
        """Execute ``code`` in an OS-isolated Python child served by this RPC broker."""
        if not isinstance(code, str):
            return ExecuteCodeRpcResult(
                status=ExecuteCodeStatus.FAILED,
                exit_code=None,
                stdout="",
                stderr="",
                stdout_truncated=False,
                stderr_truncated=False,
                rpc_calls_total=0,
                rpc_calls_allowed=0,
                rpc_calls_denied=0,
                rpc_records=(),
                pending_approvals=(),
                error="code must be a string",
            )

        run_dir = _create_private_run_dir()
        socket_path = run_dir / "rpc.sock"
        if len(os.fsencode(str(socket_path))) > MAX_UNIX_SOCKET_PATH_BYTES:
            shutil.rmtree(run_dir, ignore_errors=True)
            raise ValueError(f"RPC Unix socket path exceeds {MAX_UNIX_SOCKET_PATH_BYTES} bytes: {socket_path}")

        lib_dir = run_dir / "lib"
        os.mkdir(lib_dir, 0o700)
        runner_path = run_dir / "runner.py"
        code_path = run_dir / "user_code.py"
        rpc_token = secrets.token_hex(32)

        server_sock: socket.socket | None = None
        proc: subprocess.Popen[bytes] | None = None
        selector: selectors.BaseSelector | None = None
        clients: dict[int, _ClientConn] = {}

        rpc_records: list[RpcCallRecord] = []
        pending_approvals: list[PendingApprovalProposal] = []
        calls_total = 0
        calls_allowed = 0
        calls_denied = 0
        list_tools_calls = 0
        halted_for_approval = False
        halted_reason: str | None = None

        stdout_buf = bytearray()
        stderr_buf = bytearray()
        stdout_truncated = False
        stderr_truncated = False
        timed_out = False

        try:
            _write_private_file(lib_dir / "seraph_tools.py", _SERAPH_TOOLS_SOURCE, mode=0o400)
            _write_private_file(runner_path, _RUNNER_SOURCE, mode=0o400)
            _write_private_file(code_path, code, mode=0o400)

            server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server_sock.bind(str(socket_path))
            os.chmod(socket_path, 0o600)
            server_sock.listen(MAX_CONCURRENT_RPC_CLIENTS)
            server_sock.setblocking(False)

            try:
                child_argv = _build_isolated_child_argv(
                    run_dir=run_dir,
                    lib_dir=lib_dir,
                    runner_path=runner_path,
                    code_path=code_path,
                    socket_path=socket_path,
                )
            except SandboxIsolationUnavailable as exc:
                return ExecuteCodeRpcResult(
                    status=ExecuteCodeStatus.POLICY_DENIED,
                    exit_code=None,
                    stdout="",
                    stderr="",
                    stdout_truncated=False,
                    stderr_truncated=False,
                    rpc_calls_total=0,
                    rpc_calls_allowed=0,
                    rpc_calls_denied=0,
                    rpc_records=(),
                    pending_approvals=(),
                    error=str(exc),
                )

            proc = subprocess.Popen(
                child_argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(run_dir),
                env={},  # Stripped child environment: ZERO host env vars, ZERO credentials.
                start_new_session=True,
                close_fds=True,
            )
            assert proc.stdin is not None
            assert proc.stdout is not None
            assert proc.stderr is not None

            # Deliver bootstrap config + ephemeral RPC token strictly over stdin pipe (never disk).
            bootstrap_payload = (
                json.dumps(
                    {
                        "lib_dir": str(lib_dir),
                        "code_path": str(code_path),
                        "socket_path": str(socket_path),
                        "token": rpc_token,
                        "max_message_bytes": self._config.max_message_bytes,
                        "cpu_seconds": max(1, int(self._config.timeout_seconds) + 2),
                        "memory_bytes": _CHILD_MEMORY_BYTES,
                        "max_processes": _CHILD_MAX_PROCESSES,
                    },
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("utf-8")
            try:
                proc.stdin.write(bootstrap_payload)
                proc.stdin.flush()
            except BrokenPipeError:
                pass
            finally:
                proc.stdin.close()

            os.set_blocking(proc.stdout.fileno(), False)
            os.set_blocking(proc.stderr.fileno(), False)

            selector = selectors.DefaultSelector()
            selector.register(server_sock, selectors.EVENT_READ, data=("accept", None))
            selector.register(proc.stdout, selectors.EVENT_READ, data=("stdout", proc.stdout))
            selector.register(proc.stderr, selectors.EVENT_READ, data=("stderr", proc.stderr))

            stdout_open = True
            stderr_open = True
            deadline = time.monotonic() + self._config.timeout_seconds

            def _drain_pipe_into(stream: Any, buf: bytearray, cap: int) -> tuple[bool, bool]:
                """Drain currently available non-blocking bytes; returns (still_open, truncated)."""
                truncated = False
                while True:
                    pipe_chunk = _read_nonblocking(stream)
                    if pipe_chunk is None:
                        return True, truncated
                    if not pipe_chunk:
                        return False, truncated
                    remaining_cap = cap - len(buf)
                    if remaining_cap > 0:
                        buf.extend(pipe_chunk[:remaining_cap])
                    if len(pipe_chunk) > remaining_cap:
                        truncated = True

            def _close_client(fd: int) -> None:
                conn = clients.pop(fd, None)
                if conn is None:
                    return
                if selector is not None:
                    try:
                        selector.unregister(conn.sock)
                    except (KeyError, ValueError):
                        pass
                try:
                    conn.sock.close()
                except OSError:
                    pass

            def _queue_response(fd: int, payload: dict[str, Any]) -> None:
                conn = clients.get(fd)
                if conn is None:
                    return
                encoded = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                if len(encoded) > self._config.max_message_bytes:
                    fallback = {
                        "id": payload.get("id"),
                        "ok": False,
                        "decision": RpcPolicyDecision.TOOL_ERROR.value,
                        "error": "rpc_response_exceeds_byte_limit",
                    }
                    encoded = (json.dumps(fallback, separators=(",", ":")) + "\n").encode("utf-8")
                conn.write_buf.extend(encoded)
                conn.write_started_at = time.monotonic()
                conn.close_after_write = True
                # Attempt immediate non-blocking write; if incomplete, register EVENT_WRITE.
                try:
                    sent = conn.sock.send(conn.write_buf)
                    del conn.write_buf[:sent]
                except BlockingIOError:
                    pass
                except OSError:
                    _close_client(fd)
                    return
                if not conn.write_buf:
                    _close_client(fd)
                elif selector is not None:
                    try:
                        selector.modify(conn.sock, selectors.EVENT_WRITE, data=("client", fd))
                    except (KeyError, ValueError):
                        _close_client(fd)

            def _handle_rpc_frame(raw_line: bytes) -> tuple[dict[str, Any], bool]:
                nonlocal calls_total, calls_allowed, calls_denied, list_tools_calls
                nonlocal halted_for_approval, halted_reason
                if len(raw_line) > self._config.max_message_bytes:
                    return (
                        {
                            "id": None,
                            "ok": False,
                            "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                            "error": "rpc_message_exceeds_byte_limit",
                        },
                        False,
                    )
                try:
                    req = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return (
                        {
                            "id": None,
                            "ok": False,
                            "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                            "error": "invalid_rpc_json",
                        },
                        False,
                    )
                if not isinstance(req, dict):
                    return (
                        {
                            "id": None,
                            "ok": False,
                            "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                            "error": "rpc_request_must_be_object",
                        },
                        False,
                    )
                req_id = req.get("id")
                presented_token = req.get("token")
                if not isinstance(presented_token, str) or not hmac.compare_digest(presented_token, rpc_token):
                    return (
                        {
                            "id": req_id,
                            "ok": False,
                            "decision": RpcPolicyDecision.AUTHORITY_UNAVAILABLE.value,
                            "error": "invalid_rpc_token",
                        },
                        False,
                    )
                if halted_for_approval:
                    return (
                        {
                            "id": req_id,
                            "ok": False,
                            "decision": RpcPolicyDecision.APPROVAL_REQUIRED.value,
                            "halt": True,
                            "error": "execution_halted_pending_approval",
                        },
                        True,
                    )

                op_raw = str(req.get("op") or RpcOperation.CALL.value)
                if op_raw == RpcOperation.LIST_TOOLS.value:
                    if list_tools_calls >= _MAX_LIST_TOOLS_CALLS:
                        return (
                            {
                                "id": req_id,
                                "ok": False,
                                "decision": RpcPolicyDecision.CAP_EXCEEDED.value,
                                "error": f"list_tools call cap exceeded (max {_MAX_LIST_TOOLS_CALLS}).",
                            },
                            False,
                        )
                    list_tools_calls += 1
                    return (
                        {
                            "id": req_id,
                            "ok": True,
                            "decision": RpcPolicyDecision.ALLOWED.value,
                            "result": list(self.allowed_tool_names()),
                        },
                        False,
                    )

                if op_raw == RpcOperation.PROPOSE_BATCH.value:
                    raw_calls = req.get("calls")
                    if not isinstance(raw_calls, list) or not raw_calls or len(raw_calls) > _MAX_BATCH_PROPOSALS:
                        return (
                            {
                                "id": req_id,
                                "ok": False,
                                "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                                "error": "invalid_proposal_batch",
                            },
                            False,
                        )
                    if calls_total + len(raw_calls) > self._config.max_rpc_calls:
                        calls_denied += 1
                        rpc_records.append(
                            RpcCallRecord(
                                call_index=calls_total + 1,
                                tool_name="propose_batch",
                                decision=RpcPolicyDecision.CAP_EXCEEDED,
                                reason=f"max_rpc_calls:{self._config.max_rpc_calls}",
                            )
                        )
                        return (
                            {
                                "id": req_id,
                                "ok": False,
                                "decision": RpcPolicyDecision.CAP_EXCEEDED.value,
                                "error": f"RPC call cap exceeded (max {self._config.max_rpc_calls} calls per run).",
                            },
                            False,
                        )
                    if self._config.require_operator_grants:
                        try:
                            assert_runtime_not_revoked()
                            require_capability_authority(
                                session_id=get_current_session_id(),
                                principal=get_current_trust_principal(),
                                tool_name="execute_code",
                                arguments={"propose_batch_count": len(raw_calls)},
                            )
                        except PermissionError as exc:
                            calls_denied += 1
                            rpc_records.append(
                                RpcCallRecord(
                                    call_index=calls_total + 1,
                                    tool_name="propose_batch",
                                    decision=RpcPolicyDecision.AUTHORITY_UNAVAILABLE,
                                    reason="operator_grant_missing_or_revoked",
                                )
                            )
                            return (
                                {
                                    "id": req_id,
                                    "ok": False,
                                    "decision": RpcPolicyDecision.AUTHORITY_UNAVAILABLE.value,
                                    "error": str(exc),
                                },
                                False,
                            )

                    validated_batch: list[tuple[str, dict[str, Any], str]] = []
                    for item in raw_calls:
                        if not isinstance(item, dict):
                            return (
                                {
                                    "id": req_id,
                                    "ok": False,
                                    "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                                    "error": "invalid_proposal_entry",
                                },
                                False,
                            )
                        raw_name = str(item.get("tool") or "").strip()
                        raw_args = item.get("arguments")
                        if not raw_name or len(raw_name) > 128 or not isinstance(raw_args, dict):
                            return (
                                {
                                    "id": req_id,
                                    "ok": False,
                                    "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                                    "error": "proposal_requires_tool_and_arguments_dict",
                                },
                                False,
                            )
                        canonical = canonical_tool_name(raw_name)
                        spec = self._extra_tools.get(canonical)
                        if spec is not None:
                            is_mutating = spec.category is RpcToolCategory.MUTATING or spec.requires_approval
                            risk = spec.risk_level
                        else:
                            is_mutating, risk, _reason = _is_native_mutating_or_approval_tool(canonical)
                        if not is_mutating:
                            calls_denied += 1
                            rpc_records.append(
                                RpcCallRecord(
                                    call_index=calls_total + 1,
                                    tool_name=canonical,
                                    decision=RpcPolicyDecision.DENIED,
                                    reason="proposal_tool_unknown_or_non_mutating",
                                )
                            )
                            return (
                                {
                                    "id": req_id,
                                    "ok": False,
                                    "decision": RpcPolicyDecision.DENIED.value,
                                    "tool": canonical,
                                    "error": f"Tool '{canonical}' cannot be submitted in a mutating approval batch.",
                                },
                                False,
                            )
                        validated_batch.append((canonical, _safe_redacted_args(raw_args), risk))

                    for canonical, redacted_args, risk in validated_batch:
                        calls_total += 1
                        calls_denied += 1
                        pending_approvals.append(
                            PendingApprovalProposal(
                                tool_name=canonical,
                                arguments=redacted_args,
                                risk_level=risk,
                                reason="batched_mutating_proposal_in_execute_code",
                                call_index=calls_total,
                            )
                        )
                        rpc_records.append(
                            RpcCallRecord(
                                call_index=calls_total,
                                tool_name=canonical,
                                decision=RpcPolicyDecision.APPROVAL_REQUIRED,
                                reason="batched_mutating_proposal_in_execute_code",
                            )
                        )
                    halted_for_approval = True
                    halted_reason = "batched_mutating_proposals_require_approval"
                    return (
                        {
                            "id": req_id,
                            "ok": False,
                            "decision": RpcPolicyDecision.APPROVAL_REQUIRED.value,
                            "halt": True,
                            "error": "Batched mutating calls require operator approval; execution halted.",
                        },
                        True,
                    )

                if op_raw != RpcOperation.CALL.value:
                    return (
                        {
                            "id": req_id,
                            "ok": False,
                            "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                            "error": f"unsupported_rpc_op:{op_raw}",
                        },
                        False,
                    )

                raw_tool = req.get("tool")
                raw_arguments = req.get("arguments", {})
                if not isinstance(raw_tool, str) or not raw_tool.strip() or len(raw_tool) > 128:
                    return (
                        {
                            "id": req_id,
                            "ok": False,
                            "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                            "error": "invalid_tool_name",
                        },
                        False,
                    )
                if not isinstance(raw_arguments, dict):
                    return (
                        {
                            "id": req_id,
                            "ok": False,
                            "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                            "error": "arguments_must_be_object",
                        },
                        False,
                    )

                canonical = canonical_tool_name(raw_tool.strip())
                if calls_total >= self._config.max_rpc_calls:
                    calls_denied += 1
                    rpc_records.append(
                        RpcCallRecord(
                            call_index=calls_total + 1,
                            tool_name=canonical,
                            decision=RpcPolicyDecision.CAP_EXCEEDED,
                            reason=f"max_rpc_calls:{self._config.max_rpc_calls}",
                        )
                    )
                    return (
                        {
                            "id": req_id,
                            "ok": False,
                            "decision": RpcPolicyDecision.CAP_EXCEEDED.value,
                            "tool": canonical,
                            "error": f"RPC call cap exceeded (max {self._config.max_rpc_calls} calls per run).",
                        },
                        False,
                    )

                calls_total += 1
                response, should_halt = self._dispatch_tool_call(
                    req_id=req_id,
                    call_index=calls_total,
                    canonical_name=canonical,
                    arguments=raw_arguments,
                    rpc_records=rpc_records,
                    pending_approvals=pending_approvals,
                )
                if response.get("ok"):
                    calls_allowed += 1
                else:
                    calls_denied += 1
                if should_halt:
                    halted_for_approval = True
                    halted_reason = f"approval_required:{canonical}"
                return response, should_halt

            while True:
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    break
                if halted_for_approval and self._config.halt_on_approval_required:
                    break
                # Close any stalled client sockets whose outbound write buffer did not drain.
                for open_fd in list(clients):
                    conn = clients.get(open_fd)
                    if (
                        conn is not None
                        and conn.write_started_at is not None
                        and (now - conn.write_started_at) >= _CLIENT_WRITE_STALL_SECONDS
                    ):
                        _close_client(open_fd)

                if proc.poll() is not None and not stdout_open and not stderr_open and not clients:
                    break

                timeout_slice = max(0.0, min(0.05, deadline - now))
                events = selector.select(timeout=timeout_slice)
                # Process pipe reads before RPC frames so output emitted prior to a
                # halting RPC call is captured deterministically.
                ordered_events = sorted(
                    events,
                    key=lambda item: 0 if item[0].data[0] in ("stdout", "stderr") else 1,
                )
                for key, mask in ordered_events:
                    kind, obj = key.data
                    if kind == "accept":
                        while True:
                            try:
                                client_sock, _ = server_sock.accept()
                            except BlockingIOError:
                                break
                            except OSError:
                                break
                            if halted_for_approval or len(clients) >= MAX_CONCURRENT_RPC_CLIENTS:
                                try:
                                    client_sock.close()
                                except OSError:
                                    pass
                                continue
                            client_sock.setblocking(False)
                            fd = client_sock.fileno()
                            clients[fd] = _ClientConn(
                                sock=client_sock,
                                read_buf=bytearray(),
                                write_buf=bytearray(),
                            )
                            selector.register(client_sock, selectors.EVENT_READ, data=("client", fd))
                    elif kind == "client":
                        fd = int(obj)
                        conn = clients.get(fd)
                        if conn is None:
                            continue
                        if mask & selectors.EVENT_WRITE and conn.write_buf:
                            try:
                                sent = conn.sock.send(conn.write_buf)
                                del conn.write_buf[:sent]
                            except BlockingIOError:
                                continue
                            except OSError:
                                _close_client(fd)
                                continue
                            if not conn.write_buf and conn.close_after_write:
                                _close_client(fd)
                            continue
                        if not (mask & selectors.EVENT_READ):
                            continue
                        try:
                            chunk = conn.sock.recv(_PIPE_READ_CHUNK_BYTES)
                        except BlockingIOError:
                            continue
                        except OSError:
                            _close_client(fd)
                            continue
                        if not chunk:
                            _close_client(fd)
                            continue
                        conn.read_buf.extend(chunk)
                        if len(conn.read_buf) > self._config.max_message_bytes + 1 and b"\n" not in conn.read_buf:
                            _queue_response(
                                fd,
                                {
                                    "id": None,
                                    "ok": False,
                                    "decision": RpcPolicyDecision.PROTOCOL_ERROR.value,
                                    "error": "rpc_message_exceeds_byte_limit",
                                },
                            )
                            continue
                        if b"\n" in conn.read_buf:
                            raw_line, _rest = bytes(conn.read_buf).split(b"\n", 1)
                            response, should_halt = _handle_rpc_frame(raw_line)
                            _queue_response(fd, response)
                            if should_halt and self._config.halt_on_approval_required:
                                # Drain any pre-halt stdout/stderr already in pipe buffers once,
                                # then halt and kill the child immediately (zero post-halt window).
                                if stdout_open:
                                    still_open, trunc = _drain_pipe_into(
                                        proc.stdout, stdout_buf, self._config.max_stdout_bytes
                                    )
                                    stdout_truncated = stdout_truncated or trunc
                                    if not still_open:
                                        stdout_open = False
                                        try:
                                            selector.unregister(proc.stdout)
                                        except (KeyError, ValueError):
                                            pass
                                if stderr_open:
                                    still_open, trunc = _drain_pipe_into(
                                        proc.stderr, stderr_buf, self._config.max_stderr_bytes
                                    )
                                    stderr_truncated = stderr_truncated or trunc
                                    if not still_open:
                                        stderr_open = False
                                        try:
                                            selector.unregister(proc.stderr)
                                        except (KeyError, ValueError):
                                            pass
                                for open_fd in list(clients):
                                    _close_client(open_fd)
                                break
                    elif kind == "stdout":
                        stream = obj
                        still_open, trunc = _drain_pipe_into(stream, stdout_buf, self._config.max_stdout_bytes)
                        stdout_truncated = stdout_truncated or trunc
                        if not still_open:
                            stdout_open = False
                            selector.unregister(stream)
                    elif kind == "stderr":
                        stream = obj
                        still_open, trunc = _drain_pipe_into(stream, stderr_buf, self._config.max_stderr_bytes)
                        stderr_truncated = stderr_truncated or trunc
                        if not still_open:
                            stderr_open = False
                            selector.unregister(stream)

            if proc.poll() is None:
                kill_then_reap(proc, send_signal=_kill_process_group_sender(proc))
            else:
                proc.wait()

            exit_code = proc.returncode
        finally:
            if selector is not None:
                for fd in list(clients):
                    conn = clients.pop(fd, None)
                    if conn is not None:
                        try:
                            selector.unregister(conn.sock)
                        except (KeyError, ValueError):
                            pass
                        try:
                            conn.sock.close()
                        except OSError:
                            pass
                try:
                    selector.close()
                except OSError:
                    pass
            if server_sock is not None:
                try:
                    server_sock.close()
                except OSError:
                    pass
            if proc is not None:
                if proc.poll() is None:
                    kill_then_reap(proc, send_signal=_kill_process_group_sender(proc))
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None and not pipe.closed:
                        try:
                            pipe.close()
                        except OSError:
                            pass
            shutil.rmtree(run_dir, ignore_errors=True)

        stdout_text = stdout_buf.decode("utf-8", errors="replace")
        stderr_text = stderr_buf.decode("utf-8", errors="replace")

        # Whenever any pending approval proposals were captured (even with
        # halt_on_approval_required=False), ALWAYS surface APPROVAL_REQUIRED.
        if pending_approvals:
            return ExecuteCodeRpcResult(
                status=ExecuteCodeStatus.APPROVAL_REQUIRED,
                exit_code=exit_code,
                stdout=stdout_text,
                stderr=stderr_text,
                stdout_truncated=stdout_truncated,
                stderr_truncated=stderr_truncated,
                rpc_calls_total=calls_total,
                rpc_calls_allowed=calls_allowed,
                rpc_calls_denied=calls_denied,
                rpc_records=tuple(rpc_records),
                pending_approvals=tuple(pending_approvals),
                halted_reason=halted_reason or "mutating_tool_requires_approval",
            )

        if timed_out:
            return ExecuteCodeRpcResult(
                status=ExecuteCodeStatus.TIMED_OUT,
                exit_code=None,
                stdout=stdout_text,
                stderr=stderr_text,
                stdout_truncated=stdout_truncated,
                stderr_truncated=stderr_truncated,
                rpc_calls_total=calls_total,
                rpc_calls_allowed=calls_allowed,
                rpc_calls_denied=calls_denied,
                rpc_records=tuple(rpc_records),
                pending_approvals=tuple(pending_approvals),
                error=f"Code execution timed out after {self._config.timeout_seconds:g}s.",
            )

        if exit_code != 0:
            return ExecuteCodeRpcResult(
                status=ExecuteCodeStatus.FAILED,
                exit_code=exit_code,
                stdout=stdout_text,
                stderr=stderr_text,
                stdout_truncated=stdout_truncated,
                stderr_truncated=stderr_truncated,
                rpc_calls_total=calls_total,
                rpc_calls_allowed=calls_allowed,
                rpc_calls_denied=calls_denied,
                rpc_records=tuple(rpc_records),
                pending_approvals=tuple(pending_approvals),
                error=f"Execution failed with exit code {exit_code}.",
            )

        return ExecuteCodeRpcResult(
            status=ExecuteCodeStatus.SUCCEEDED,
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
            rpc_calls_total=calls_total,
            rpc_calls_allowed=calls_allowed,
            rpc_calls_denied=calls_denied,
            rpc_records=tuple(rpc_records),
            pending_approvals=tuple(pending_approvals),
        )

    def _dispatch_tool_call(
        self,
        *,
        req_id: Any,
        call_index: int,
        canonical_name: str,
        arguments: dict[str, Any],
        rpc_records: list[RpcCallRecord],
        pending_approvals: list[PendingApprovalProposal],
    ) -> tuple[dict[str, Any], bool]:
        """Apply policy/authority admission and invoke an allowlisted tool."""
        spec = self._extra_tools.get(canonical_name)
        if spec is not None:
            if spec.category is RpcToolCategory.MUTATING or spec.requires_approval:
                redacted = _safe_redacted_args(arguments)
                proposal = PendingApprovalProposal(
                    tool_name=canonical_name,
                    arguments=redacted,
                    risk_level=spec.risk_level,
                    reason="mutating_or_approval_required_in_execute_code",
                    call_index=call_index,
                )
                pending_approvals.append(proposal)
                rpc_records.append(
                    RpcCallRecord(
                        call_index=call_index,
                        tool_name=canonical_name,
                        decision=RpcPolicyDecision.APPROVAL_REQUIRED,
                        reason=proposal.reason,
                    )
                )
                return (
                    {
                        "id": req_id,
                        "ok": False,
                        "decision": RpcPolicyDecision.APPROVAL_REQUIRED.value,
                        "halt": self._config.halt_on_approval_required,
                        "tool": canonical_name,
                        "error": f"Tool '{canonical_name}' requires operator approval and cannot execute silently.",
                    },
                    self._config.halt_on_approval_required,
                )
            handler: Callable[..., Any] = spec.handler
        else:
            needs_approval, risk_level, approval_reason = _is_native_mutating_or_approval_tool(canonical_name)
            if needs_approval:
                redacted = _safe_redacted_args(arguments)
                proposal = PendingApprovalProposal(
                    tool_name=canonical_name,
                    arguments=redacted,
                    risk_level=risk_level,
                    reason=f"mutating_or_approval_required_in_execute_code:{approval_reason}",
                    call_index=call_index,
                )
                pending_approvals.append(proposal)
                rpc_records.append(
                    RpcCallRecord(
                        call_index=call_index,
                        tool_name=canonical_name,
                        decision=RpcPolicyDecision.APPROVAL_REQUIRED,
                        reason=proposal.reason,
                    )
                )
                return (
                    {
                        "id": req_id,
                        "ok": False,
                        "decision": RpcPolicyDecision.APPROVAL_REQUIRED.value,
                        "halt": self._config.halt_on_approval_required,
                        "tool": canonical_name,
                        "error": f"Tool '{canonical_name}' requires operator approval and cannot execute silently.",
                    },
                    self._config.halt_on_approval_required,
                )

            if canonical_name not in self._config.allowed_native_tools:
                rpc_records.append(
                    RpcCallRecord(
                        call_index=call_index,
                        tool_name=canonical_name,
                        decision=RpcPolicyDecision.DENIED,
                        reason="tool_not_in_rpc_allowlist",
                    )
                )
                return (
                    {
                        "id": req_id,
                        "ok": False,
                        "decision": RpcPolicyDecision.DENIED.value,
                        "tool": canonical_name,
                        "error": f"Tool '{canonical_name}' is not in the execute_code read-only RPC allowlist.",
                    },
                    False,
                )

            policy_mode = get_current_tool_policy_mode()
            if not is_tool_allowed(canonical_name, policy_mode):
                rpc_records.append(
                    RpcCallRecord(
                        call_index=call_index,
                        tool_name=canonical_name,
                        decision=RpcPolicyDecision.DENIED,
                        reason=f"tool_policy_mode_denied:{policy_mode}",
                    )
                )
                return (
                    {
                        "id": req_id,
                        "ok": False,
                        "decision": RpcPolicyDecision.DENIED.value,
                        "tool": canonical_name,
                        "error": f"Tool '{canonical_name}' is blocked by tool policy mode '{policy_mode}'.",
                    },
                    False,
                )

            resolved_handler = _resolve_native_tool(canonical_name)
            if resolved_handler is None:
                rpc_records.append(
                    RpcCallRecord(
                        call_index=call_index,
                        tool_name=canonical_name,
                        decision=RpcPolicyDecision.DENIED,
                        reason="tool_handler_unavailable",
                    )
                )
                return (
                    {
                        "id": req_id,
                        "ok": False,
                        "decision": RpcPolicyDecision.DENIED.value,
                        "tool": canonical_name,
                        "error": f"Tool '{canonical_name}' handler is unavailable.",
                    },
                    False,
                )
            handler = resolved_handler

        if self._config.require_operator_grants:
            try:
                require_capability_authority(
                    session_id=get_current_session_id(),
                    principal=get_current_trust_principal(),
                    tool_name=canonical_name,
                    arguments=arguments,
                )
            except PermissionError as exc:
                rpc_records.append(
                    RpcCallRecord(
                        call_index=call_index,
                        tool_name=canonical_name,
                        decision=RpcPolicyDecision.AUTHORITY_UNAVAILABLE,
                        reason="operator_grant_missing_or_revoked",
                    )
                )
                return (
                    {
                        "id": req_id,
                        "ok": False,
                        "decision": RpcPolicyDecision.AUTHORITY_UNAVAILABLE.value,
                        "tool": canonical_name,
                        "error": str(exc),
                    },
                    False,
                )

        try:
            raw_result = handler(**arguments)
            if self._config.require_operator_grants:
                assert_runtime_not_revoked()
        except PermissionError as exc:
            rpc_records.append(
                RpcCallRecord(
                    call_index=call_index,
                    tool_name=canonical_name,
                    decision=RpcPolicyDecision.AUTHORITY_UNAVAILABLE,
                    reason="tool_permission_denied",
                )
            )
            return (
                {
                    "id": req_id,
                    "ok": False,
                    "decision": RpcPolicyDecision.AUTHORITY_UNAVAILABLE.value,
                    "tool": canonical_name,
                    "error": str(exc),
                },
                False,
            )
        except Exception as exc:
            rpc_records.append(
                RpcCallRecord(
                    call_index=call_index,
                    tool_name=canonical_name,
                    decision=RpcPolicyDecision.TOOL_ERROR,
                    reason=type(exc).__name__,
                )
            )
            return (
                {
                    "id": req_id,
                    "ok": False,
                    "decision": RpcPolicyDecision.TOOL_ERROR.value,
                    "tool": canonical_name,
                    "error": f"Tool '{canonical_name}' failed: {type(exc).__name__}",
                },
                False,
            )

        json_safe = _coerce_json_safe(raw_result)
        rpc_records.append(
            RpcCallRecord(
                call_index=call_index,
                tool_name=canonical_name,
                decision=RpcPolicyDecision.ALLOWED,
            )
        )
        return (
            {
                "id": req_id,
                "ok": True,
                "decision": RpcPolicyDecision.ALLOWED.value,
                "tool": canonical_name,
                "result": json_safe,
            },
            False,
        )


def _read_nonblocking(stream: Any) -> bytes | None:
    try:
        return os.read(stream.fileno(), _PIPE_READ_CHUNK_BYTES)
    except BlockingIOError:
        return None
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return None
        return b""


def _scrub_inline_secret_text(value: str) -> str:
    scrubbed = value
    for pattern in _INLINE_SECRET_PATTERNS:
        scrubbed = pattern.sub("[REDACTED]", scrubbed)
    return scrubbed


def _scrub_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 16:
        return "[REDACTED]"
    if isinstance(value, str):
        return _scrub_inline_secret_text(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if looks_secret_bearing(key_str):
                out[key_str] = "[REDACTED]"
            else:
                out[key_str] = _scrub_value(v, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_scrub_value(item, depth=depth + 1) for item in value]
    return value


def _safe_redacted_args(arguments: dict[str, Any]) -> dict[str, Any]:
    scrubbed = _scrub_value(arguments)
    redacted = redact_for_audit(scrubbed)
    if isinstance(redacted, dict):
        return redacted
    return {"redacted": True}


def _coerce_json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)


def format_rpc_execution_output(result: ExecuteCodeRpcResult) -> str:
    """Format an ``ExecuteCodeRpcResult`` into bounded LLM-facing output."""
    stdout = result.stdout
    if result.stdout_truncated:
        suffix = "\n...[stdout truncated to 64 KiB]"
        stdout = stdout + suffix

    if result.status is ExecuteCodeStatus.APPROVAL_REQUIRED:
        summary_json = json.dumps(result.approval_batch_summary(), ensure_ascii=False, indent=2)
        if stdout:
            return f"{stdout}\n--- approval_required ---\n{summary_json}"
        return f"--- approval_required ---\n{summary_json}"

    if result.status is ExecuteCodeStatus.POLICY_DENIED:
        message = result.error or "Code execution denied by sandbox isolation policy."
        return f"Error: {message}"

    if result.status is ExecuteCodeStatus.TIMED_OUT:
        message = result.error or "Code execution timed out."
        return f"Error: {message}"

    if result.status is ExecuteCodeStatus.FAILED:
        code_label = result.exit_code if result.exit_code is not None else -1
        if result.stderr:
            stderr = result.stderr + ("\n...[stderr truncated]" if result.stderr_truncated else "")
            return f"Exit code {code_label}:\n{stdout}\n--- stderr ---\n{stderr}"
        return f"Exit code {code_label}:\n{stdout}" if stdout else f"Execution failed with exit code {code_label}."

    return stdout if stdout else "(no output)"


__all__ = [
    "CLOSED_READ_ONLY_RPC_ALLOWLIST",
    "DEFAULT_MAX_RPC_CALLS",
    "DEFAULT_TIMEOUT_SECONDS",
    "ExecuteCodeRpcBroker",
    "ExecuteCodeRpcConfig",
    "ExecuteCodeRpcResult",
    "ExecuteCodeStatus",
    "MAX_RPC_MESSAGE_BYTES",
    "MAX_STDERR_BYTES",
    "MAX_STDOUT_BYTES",
    "MAX_TIMEOUT_SECONDS",
    "PendingApprovalProposal",
    "RpcCallRecord",
    "RpcOperation",
    "RpcPolicyDecision",
    "RpcToolCategory",
    "RpcToolSpec",
    "SandboxIsolationUnavailable",
    "format_rpc_execution_output",
]

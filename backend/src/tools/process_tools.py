"""Container-scoped shell and process runtime tools."""

from __future__ import annotations

import concurrent.futures
import contextvars
import json
import logging
import os
import queue
import selectors
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from smolagents import Tool

from config.settings import settings
from src.approval.runtime import get_current_session_id
from src.execution import agent_network_allowlist
from src.execution import macos_socket_forwarder
from src.execution import process_isolation as process_sandbox
from src.execution import process_seatbelt
from src.execution import seatbelt_supervisor
from src.tools.policy import get_tool_execution_boundaries, get_tool_risk_level
from src.workspace import (
    AgentAccessIndex,
    AgentWorkspaceAccess,
    WorkspaceStateError,
    agent_workspace_view_policy,
)

logger = logging.getLogger(__name__)

_run_command_audit_payload: contextvars.ContextVar[tuple[str, dict[str, Any]] | None] = contextvars.ContextVar(
    "run_command_audit_payload",
    default=None,
)
_start_process_audit_payload: contextvars.ContextVar[tuple[str, dict[str, Any]] | None] = contextvars.ContextVar(
    "start_process_audit_payload",
    default=None,
)
_list_processes_audit_payload: contextvars.ContextVar[tuple[str, dict[str, Any]] | None] = contextvars.ContextVar(
    "list_processes_audit_payload",
    default=None,
)
_read_process_output_audit_payload: contextvars.ContextVar[tuple[str, dict[str, Any]] | None] = contextvars.ContextVar(
    "read_process_output_audit_payload",
    default=None,
)
_stop_process_audit_payload: contextvars.ContextVar[tuple[str, dict[str, Any]] | None] = contextvars.ContextVar(
    "stop_process_audit_payload",
    default=None,
)

_COMMAND_NAME_ALLOWLIST = {
    "pwd",
    "ls",
    "find",
    "cat",
    "head",
    "tail",
    "wc",
    "grep",
    "rg",
    "sed",
    "git",
    "python",
    "python3",
    "uv",
    "pytest",
    "npm",
    "node",
}
_COMMAND_NAME_BLOCKLIST = {
    "bash",
    "sh",
    "zsh",
    "fish",
    "ksh",
    "sudo",
    "su",
    "ssh",
    "scp",
    "sftp",
    "curl",
    "wget",
    "nc",
    "ncat",
    "netcat",
    "telnet",
    "rm",
    "rmdir",
    "mkfs",
    "dd",
    "reboot",
    "shutdown",
    "launchctl",
    "systemctl",
    "service",
    "killall",
    "pkill",
    "osascript",
    "open",
}
_EXECUTABLE_META_CHARS = set("|&;<>()`$\n\r\t ")
_OUTPUT_CHAR_LIMIT = 12_000
_PROCESS_OUTPUT_DEFAULT = 4_000
_PROCESS_OUTPUT_MAX = 24_000
_COMMAND_TIMEOUT_MAX = 300
# The process manager already applies tighter display/timeout limits. These
# resource ceilings are the hard local profile carried by every child. The
# lower display limit remains an intentional operator/UI bound.
_PROCESS_CPU_SECONDS = 300
# RLIMIT_AS bounds virtual reservations, not resident memory: V8 reserves
# more than 512 MiB before running any script, so node/npm could not start
# under the earlier value (#1103).  The fixed ceiling matches #1065's
# repository sandbox (repo_isolation.ADDRESS_SPACE_BYTES).
_PROCESS_MEMORY_BYTES = 8 * 1024 * 1024 * 1024
_PROCESS_PID_LIMIT = 64
_PROCESS_OUTPUT_BYTES = 1 * 1024 * 1024
_PROCESS_PIPE_CHUNK_BYTES = 64 * 1024
_PROCESS_STOP_WAIT_SECONDS = 1.0
_PROCESS_IDENTITY_RETRY_ATTEMPTS = 5
_PROCESS_IDENTITY_RETRY_DELAY_SECONDS = 0.01
_GIT_PATHSPEC_FILE_MAX_BYTES = 1 * 1024 * 1024
_GIT_PATHSPEC_FILE_MAX_ENTRIES = 4096
_SECRET_FILE_NAMES = {
    ".env",
    ".envrc",
    ".dockerconfigjson",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".vault-key",
    "credentials",
    "credentials.json",
    "google_calendar_token.json",
    "google_credentials.json",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "known_hosts",
    "private_key",
    "secrets.json",
}
_SECRET_FILE_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
)
_SECRET_PATH_PARTS = {
    ".aws",
    ".azure",
    ".config/gcloud",
    ".docker",
    ".gnupg",
    ".ssh",
}
_DANGEROUS_FIND_ACTIONS = {
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
}
_NETWORK_SCRIPT_MARKERS = (
    "import socket",
    "from socket import",
    "import http.client",
    "from http.client import",
    "import urllib.request",
    "from urllib.request import",
    "import requests",
    "from requests import",
    "import httpx",
    "from httpx import",
    "fetch(",
    "net.connect",
    "http.request",
    "https.request",
    "require('net')",
    'require("net")',
    "require('http')",
    'require("http")',
    "require('https')",
    'require("https")',
)
_GIT_NETWORK_SUBCOMMANDS = frozenset(
    {
        "clone",
        "fetch",
        "pull",
        "push",
        "remote",
        "submodule",
        "fetch-pack",
        "receive-pack",
        "send-pack",
    }
)
_NPM_NETWORK_SUBCOMMANDS = frozenset(
    {
        "install",
        "ci",
        "update",
        "publish",
        "pack",
        "link",
        "outdated",
        "audit",
        "view",
        "info",
        "search",
        "exec",
        "run",
        "test",
        "start",
        "restart",
        "uninstall",
        "unpublish",
        "deprecate",
        "dist-tag",
        "access",
        "owner",
        "team",
        "token",
        "profile",
        "whoami",
        "login",
        "logout",
        "adduser",
        "fund",
    }
)
_UV_NETWORK_SUBCOMMANDS = frozenset(
    {
        "run",
        "pip",
        "sync",
        "lock",
        "add",
        "remove",
        "tool",
        "publish",
        "build",
        "python",
    }
)
_NETWORK_CAPABLE_FLAGS = {
    "--registry",
    "--proxy",
    "--https-proxy",
    "--http-proxy",
    "--fetch-retries",
    "--fetch-retry-factor",
    "--fetch-retry-maxtimeout",
    "--index-url",
    "--extra-index-url",
    "--default-index",
    "--find-links",
    "--allow-insecure-host",
    "--upload-pack",
    "--receive-pack",
    "--exec-path",
    "--config",
    "--config-env",
    "--userconfig",
    "--globalconfig",
}
_NETWORK_CAPABLE_FLAG_PREFIXES = tuple(f"{flag}=" for flag in _NETWORK_CAPABLE_FLAGS)
_NETWORK_ARGUMENT_PREFIXES = ("http://", "https://", "ssh://", "git@")
_GIT_SAFE_INLINE_CONFIG_KEYS = frozenset({"user.name", "user.email"})
_GIT_PATH_VALUE_OPTIONS = frozenset(
    {
        "-C",
        "--git-dir",
        "--work-tree",
        "--exec-path",
        "--output",
        "--output-directory",
        "--file",
        "--template",
        "--notes-file",
        "--order-file",
        "--pathspec-from-file",
        "--exclude",
        "--include",
        "--export-marks",
        "--import-marks",
    }
)
_GIT_NON_PATH_VALUE_OPTIONS = frozenset(
    {
        "-c",
        "--config-env",
        "--upload-pack",
        "--receive-pack",
        "--namespace",
    }
)
_GIT_ATTACHED_PATH_OPTION_PREFIXES = (
    "--git-dir=",
    "--work-tree=",
    "--exec-path=",
    "--output=",
    "--output-directory=",
    "--file=",
    "--template=",
    "--notes-file=",
    "--order-file=",
    "--pathspec-from-file=",
    "--exclude=",
    "--include=",
    "--export-marks=",
    "--import-marks=",
)
_GIT_SHORT_ATTACHED_PATH_OPTION_PREFIXES = ("-C", "-F", "-O", "-o", "-f")
_ENV_ALLOWLIST = {
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TZ",
    "CI",
    "PYTHONPATH",
    "VIRTUAL_ENV",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _workspace_root() -> Path:
    return Path(settings.workspace_dir).resolve()


def _private_runtime_dir(path: Path) -> Path:
    """Create or verify every component of ``path`` below the temp dir as this user's private directory.

    The worker root is bound read-write into the sandbox by path (#1399
    re-review S4). Each component from ``<tmp>/seraph_runtime`` down must be a
    real directory (``lstat``: never a symlink) owned by this user; a
    group/other-accessible one of ours is tightened to 0700. Anything else
    (another local user created it first, or planted a symlink) fails closed
    with ``worker_root_unsafe``. Once the top component is ours and 0700,
    nobody else can swap a component, so the path stays what was checked.
    """
    base = Path(tempfile.gettempdir())
    current = base
    uid = os.geteuid()
    for part in path.relative_to(base).parts:
        current = current / part
        try:
            os.mkdir(current, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(current)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
            raise process_sandbox.blocked("worker_root_unsafe", str(current))
        if stat.S_IMODE(info.st_mode) & 0o077:
            os.chmod(current, 0o700)
    return path


def _runtime_root() -> Path:
    workspace_tag = uuid.uuid5(uuid.NAMESPACE_URL, str(_workspace_root()))
    return _private_runtime_dir(Path(tempfile.gettempdir()) / "seraph_runtime" / str(workspace_tag))


def _prepare_runtime_dir(path: Path) -> Path:
    return _private_runtime_dir(path)


def _process_runtime_root() -> Path:
    return _prepare_runtime_dir(_runtime_root() / "processes")


def _worker_runtime_root(worker_id: str) -> Path:
    return _prepare_runtime_dir(_runtime_root() / "workers" / worker_id)


def _normalize_cwd(raw_cwd: str | None) -> Path:
    candidate = (raw_cwd or "").strip()
    if not candidate:
        return _workspace_root()

    raw_path = Path(candidate)
    resolved = (raw_path if raw_path.is_absolute() else (_workspace_root() / raw_path)).resolve()
    try:
        resolved.relative_to(_workspace_root())
    except ValueError as exc:
        raise ValueError("cwd must stay within the workspace.") from exc
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError("cwd must point to an existing workspace directory.")
    if AgentAccessIndex(_workspace_root()).access(resolved) is AgentWorkspaceAccess.DENIED:
        raise ValueError("cwd cannot target runtime-owned workspace state.")
    return resolved


def _ensure_workspace_scoped_path(raw_path: str, cwd: Path, *, label: str) -> None:
    candidate = (raw_path or "").strip()
    if not candidate:
        raise ValueError(f"{label} is required.")
    resolved = (Path(candidate) if Path(candidate).is_absolute() else (cwd / candidate)).resolve()
    try:
        resolved.relative_to(_workspace_root())
    except ValueError as exc:
        raise ValueError(f"{label} must stay within the workspace.") from exc


def _is_secret_like_workspace_path(
    path: Path,
    index: AgentAccessIndex | None = None,
    *,
    include_ancestors: bool = True,
) -> bool:
    workspace_relative = path.relative_to(_workspace_root())
    normalized_parts = tuple(part.lower() for part in workspace_relative.parts)
    normalized_posix = "/".join(normalized_parts)
    if any(
        normalized_posix == secret_part or normalized_posix.startswith(f"{secret_part}/")
        for secret_part in _SECRET_PATH_PARTS
    ):
        return True

    name = path.name.lower()
    if name in _SECRET_FILE_NAMES or name.startswith(".env."):
        return True
    if any(name.endswith(suffix) for suffix in _SECRET_FILE_SUFFIXES):
        return True
    if any(token in name for token in ("credential", "secret", "token")):
        return True
    # Process arguments are reads, so only registry state denied outright
    # (secrets, the database and its sidecars, credential-bearing settings)
    # is refused here; the name lists above stay as defence in depth.
    index = index or AgentAccessIndex(_workspace_root())
    return index.access(path, include_ancestors=include_ancestors) is AgentWorkspaceAccess.DENIED


def _directory_contains_secret_like_workspace_path(path: Path) -> bool:
    if not path.exists() or not path.is_dir():
        return False
    workspace = _workspace_root()
    # One registry index serves the whole scan.  The search root and its
    # ancestors were already classified by the caller, and this top-down walk
    # classifies every directory before entering it, so each entry needs only
    # its own name and inode checked; the first refused entry ends the scan.
    # Directory symlinks are followed to their resolved target, because
    # ``grep -R``, ``rg -L`` and ``find -L`` follow them: the scan must see
    # what the command will read.  Visited directory inodes bound cycles.
    index = AgentAccessIndex(workspace)
    pending = [path.resolve()]
    visited: set[tuple[int, int]] = set()
    while pending:
        directory = pending.pop()
        try:
            metadata = directory.stat()
            entries = list(os.scandir(directory))
        except OSError:
            return True
        if (metadata.st_dev, metadata.st_ino) in visited:
            continue
        visited.add((metadata.st_dev, metadata.st_ino))
        for entry in entries:
            candidate = Path(entry.path)
            try:
                is_symlink = entry.is_symlink()
                resolved = candidate.resolve() if is_symlink else candidate
                resolved.relative_to(workspace)
            except (OSError, ValueError):
                return True
            if _is_secret_like_workspace_path(resolved, index, include_ancestors=is_symlink):
                return True
            try:
                if entry.is_dir(follow_symlinks=True):
                    pending.append(resolved)
            except OSError:
                return True
    return False


def _ensure_process_accessible_path(raw_path: str, cwd: Path, *, label: str) -> None:
    _ensure_workspace_scoped_path(raw_path, cwd, label=label)
    candidate = (raw_path or "").strip()
    resolved = (Path(candidate) if Path(candidate).is_absolute() else (cwd / candidate)).resolve()
    if _is_secret_like_workspace_path(resolved):
        raise ValueError(f"{label} cannot target secret-like workspace files.")


def _ensure_process_search_path(raw_path: str, cwd: Path, *, label: str) -> None:
    _ensure_process_accessible_path(raw_path, cwd, label=label)
    candidate = (raw_path or "").strip()
    resolved = (Path(candidate) if Path(candidate).is_absolute() else (cwd / candidate)).resolve()
    if _directory_contains_secret_like_workspace_path(resolved):
        raise ValueError(
            f"{label} cannot recursively search workspace paths containing secret-like files; "
            "search a subdirectory such as notes/ instead."
        )


def _normalize_command(command: str) -> str:
    normalized = (command or "").strip()
    if not normalized:
        raise ValueError("command is required.")
    if any(char in _EXECUTABLE_META_CHARS for char in normalized):
        raise ValueError("command must be a single executable token without shell metacharacters.")

    if "/" in normalized:
        # A workspace executable is still arbitrary code: a shebang, dynamic
        # import, or child process can open a socket after the marker checks
        # below have run.  Until the runtime has an OS-level egress boundary,
        # only the named command allowlist is adopted.  Workspace scripts may
        # still be passed as arguments to the allowlisted interpreters.
        raise ValueError(
            "workspace executable paths are not adopted; use an allowlisted command name."
        )

    lowered = normalized.lower()
    if lowered in _COMMAND_NAME_BLOCKLIST:
        raise ValueError(f"command '{normalized}' is blocked in the process runtime.")
    if lowered not in _COMMAND_NAME_ALLOWLIST:
        raise ValueError(f"command '{normalized}' is not allowed in the process runtime.")
    if lowered in {"python", "python3"}:
        return sys.executable
    # Return the canonical allowlisted name: a case variant such as ``SED``
    # would otherwise skip every per-command validator and the sed sandbox
    # while still resolving on a case-insensitive filesystem.
    return lowered


def _parse_args_json(raw_args_json: str | None) -> list[str]:
    normalized = (raw_args_json or "").strip()
    if not normalized:
        return []
    try:
        payload = json.loads(normalized)
    except json.JSONDecodeError as exc:
        raise ValueError("args_json must be valid JSON.") from exc
    if not isinstance(payload, list):
        raise ValueError("args_json must decode to an array.")
    args: list[str] = []
    for item in payload:
        if isinstance(item, (dict, list)):
            raise ValueError("args_json entries must be scalar values.")
        arg = str(item)
        if "\n" in arg or "\r" in arg:
            raise ValueError("args_json entries cannot contain newlines.")
        args.append(arg)
    return args


def _validate_interpreter_args(executable: str, args: list[str]) -> None:
    command_name = Path(executable).name
    if command_name in {"python", "python3"} and args[:1] and args[0] in {"-c", "-m"}:
        raise ValueError("Inline Python execution belongs in execute_code, not the process runtime.")
    if command_name == "node" and args[:1] and args[0] == "-e":
        raise ValueError("Inline Node execution is not allowed in the process runtime.")
    if command_name == "uv" and len(args) >= 2 and args[0] == "run" and args[1] == "-m":
        raise ValueError("uv run -m is not allowed in the process runtime.")


def _reject_network_capable_package_args(command_name: str, args: list[str]) -> None:
    """Reject package/VCS operations that can contact a remote service."""
    if command_name not in {"git", "npm", "uv"}:
        return

    for index, arg in enumerate(args):
        lowered = arg.strip().lower()
        if command_name == "git" and arg == "-c":
            config_value = args[index + 1].strip().lower() if index + 1 < len(args) else ""
            # Native fixture commits need identity settings. Every other
            # inline setting remains denied because aliases, hooks, remote
            # rewrites, and proxy values can add an egress or shell path.
            config_key = config_value.split("=", 1)[0].strip()
            if config_key not in _GIT_SAFE_INLINE_CONFIG_KEYS:
                raise ValueError("git network-capable config is blocked in the process runtime.")
            continue
        if lowered.startswith(_NETWORK_ARGUMENT_PREFIXES):
            raise ValueError(f"{command_name} network destinations are blocked in the process runtime.")
        if lowered in _NETWORK_CAPABLE_FLAGS or lowered.startswith(_NETWORK_CAPABLE_FLAG_PREFIXES):
            raise ValueError(f"{command_name} network-capable flags are blocked in the process runtime.")

    # Options that take a value must be skipped while locating the subcommand;
    # otherwise ``git -C workspace status`` would mistake the path for it.
    value_options = {
        "git": {
            "-C",
            "-c",
            "--config-env",
            "--upload-pack",
            "--receive-pack",
            "--exec-path",
            "--pathspec-from-file",
        },
        "npm": {"--registry", "--proxy", "--https-proxy", "--userconfig", "--globalconfig"},
        "uv": {"--index-url", "--extra-index-url", "--default-index", "--find-links", "--proxy"},
    }[command_name]
    subcommand: str | None = None
    index = 0
    while index < len(args):
        arg = args[index]
        lowered = arg.lower()
        if lowered in value_options:
            index += 2
            continue
        if lowered == "--":
            if index + 1 < len(args):
                subcommand = args[index + 1].lower()
            break
        if lowered.startswith("-"):
            index += 1
            continue
        subcommand = lowered
        break

    blocked = {
        "git": _GIT_NETWORK_SUBCOMMANDS,
        "npm": _NPM_NETWORK_SUBCOMMANDS,
        "uv": _UV_NETWORK_SUBCOMMANDS,
    }[command_name]
    if subcommand in blocked:
        raise ValueError(f"{command_name} subcommand '{subcommand}' is blocked in the process runtime.")


def _reject_network_script_markers(script_path: Path) -> None:
    try:
        body = script_path.read_text(encoding="utf-8", errors="ignore").lower()
    except OSError as exc:
        raise ValueError("script path must point to a readable workspace file.") from exc
    if any(marker in body for marker in _NETWORK_SCRIPT_MARKERS):
        raise ValueError("script network clients are blocked in the process runtime.")


def _validate_git_line_range_path(raw_range: str, cwd: Path) -> None:
    """Validate the file component of Git's ``-L <range>:<path>`` option."""
    value = str(raw_range)
    parts = value.split(":")
    if value.startswith(":") and len(parts) >= 3:
        path = ":".join(parts[2:])
    elif len(parts) >= 2:
        path = ":".join(parts[1:])
    else:
        path = ""
    if path:
        _ensure_process_accessible_path(path, cwd, label="git path argument")


def _git_pathspec_parts(raw_entry: str) -> tuple[str, bool]:
    """Return a pathspec's path portion and whether it is root-relative.

    Git pathspec files contain pathspec syntax rather than shell arguments. We
    accept the bounded subset needed by workspace operations, while still
    validating the actual path portion for traversal and secret-like names.
    Magic prefixes and the short exclusion prefixes are stripped only for
    validation; Git receives the original entry unchanged.
    """
    entry = str(raw_entry)
    root_relative = False
    if entry.startswith(":/"):
        root_relative = True
        entry = entry[2:]
    elif entry.startswith(":("):
        close = entry.find(")", 2)
        if close < 0:
            raise ValueError("git pathspec magic must be closed.")
        magic = {part.strip().lower() for part in entry[2:close].split(",") if part.strip()}
        root_relative = "top" in magic
        entry = entry[close + 1 :]
    elif entry.startswith(("!", "^")):
        entry = entry[1:]
    if not entry:
        raise ValueError("git pathspec entries cannot be empty.")
    return entry, root_relative


def _validate_git_pathspec_entry(raw_entry: str, cwd: Path) -> None:
    """Validate one decoded pathspec from ``--pathspec-from-file``.

    Pathspec files are read by Git after this validator returns, so every
    entry is checked before the child starts. Existing glob matches are also
    inspected so a broad pattern cannot select a secret-like workspace file.
    """
    entry = str(raw_entry)
    if "\x00" in entry:
        raise ValueError("git pathspec entries cannot contain NUL bytes.")
    path_value, root_relative = _git_pathspec_parts(entry)
    base = _workspace_root() if root_relative else cwd
    resolved = (Path(path_value) if Path(path_value).is_absolute() else (base / path_value)).resolve()
    try:
        resolved.relative_to(_workspace_root())
    except ValueError as exc:
        raise ValueError("git pathspec must stay within the workspace.") from exc

    # Validate the syntactic path even when a glob has no current match. This
    # catches traversal and direct secret names without requiring the target
    # file to exist yet.
    if _is_secret_like_workspace_path(resolved):
        raise ValueError("git pathspec cannot target secret-like workspace files.")

    # Glob pathspecs are legitimate Git input. Enumerate a bounded set of
    # current matches to ensure a broad pattern cannot select a secret-like
    # file that already exists. A pattern with too many matches fails closed.
    if any(char in path_value for char in "*?["):
        try:
            matches = list(base.glob(path_value))
        except (OSError, ValueError, NotImplementedError) as exc:
            raise ValueError("git pathspec pattern cannot be inspected safely.") from exc
        if len(matches) > _GIT_PATHSPEC_FILE_MAX_ENTRIES:
            raise ValueError("git pathspec pattern matches too many workspace paths.")
        for match in matches:
            try:
                match_resolved = match.resolve()
                match_resolved.relative_to(_workspace_root())
            except (OSError, ValueError) as exc:
                raise ValueError("git pathspec must stay within the workspace.") from exc
            if _is_secret_like_workspace_path(match_resolved):
                raise ValueError("git pathspec cannot select secret-like workspace files.")


def _validate_git_pathspec_file(raw_path: str, cwd: Path, *, nul_mode: bool) -> None:
    """Read and validate every entry in a Git pathspec file before spawning."""
    if str(raw_path).strip() == "-":
        raise ValueError("--pathspec-from-file=- is not supported by the workspace runtime.")
    _ensure_process_accessible_path(raw_path, cwd, label="--pathspec-from-file path")
    candidate = Path(raw_path)
    file_path = candidate if candidate.is_absolute() else (cwd / candidate)
    if file_path.is_symlink():
        raise ValueError("--pathspec-from-file cannot be a symbolic link.")
    resolved = file_path.resolve()
    if not resolved.is_file():
        raise ValueError("--pathspec-from-file must point to a regular workspace file.")
    try:
        with resolved.open("rb") as pathspec_file:
            data = pathspec_file.read(_GIT_PATHSPEC_FILE_MAX_BYTES + 1)
    except OSError as exc:
        raise ValueError("--pathspec-from-file must be readable by the process runtime.") from exc
    if len(data) > _GIT_PATHSPEC_FILE_MAX_BYTES:
        raise ValueError("Git pathspec file exceeds the bounded workspace limit.")
    delimiter = b"\x00" if nul_mode else b"\n"
    raw_entries = data.split(delimiter)
    if raw_entries and raw_entries[-1] == b"":
        raw_entries.pop()
    if len(raw_entries) > _GIT_PATHSPEC_FILE_MAX_ENTRIES:
        raise ValueError("Git pathspec file contains too many entries.")
    if not raw_entries:
        raise ValueError("Git pathspec file cannot be empty.")
    for raw_entry in raw_entries:
        try:
            entry = raw_entry.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Git pathspec file must contain UTF-8 entries.") from exc
        if not entry:
            raise ValueError("Git pathspec entries cannot be empty.")
        _validate_git_pathspec_entry(entry, cwd)


def _validate_git_workspace_args(args: list[str], cwd: Path) -> None:
    """Validate Git path operands before spawning the child process.

    Git accepts path operands for many subcommands and its ``--`` separator
    turns every following token into a pathspec.  Treating those values as
    opaque command arguments lets ``git diff --no-index`` read arbitrary
    files, even though the process runtime advertises workspace-only paths.
    Relative operands are resolved against the already-bound workspace cwd;
    absolute paths and traversal are rejected by the same resolver used by
    the other process commands.
    """
    pathspec_mode = False
    index = 0
    while index < len(args):
        arg = args[index]
        if pathspec_mode:
            _ensure_process_accessible_path(arg, cwd, label="git path argument")
            index += 1
            continue
        if arg == "--":
            pathspec_mode = True
            index += 1
            continue
        if arg in _GIT_PATH_VALUE_OPTIONS:
            if index + 1 >= len(args):
                raise ValueError(f"{arg} requires a path argument.")
            if arg == "--pathspec-from-file":
                _validate_git_pathspec_file(
                    args[index + 1],
                    cwd,
                    nul_mode="--pathspec-file-nul" in args,
                )
            else:
                _ensure_process_accessible_path(args[index + 1], cwd, label=f"{arg} path")
            index += 2
            continue
        if arg in _GIT_NON_PATH_VALUE_OPTIONS:
            if index + 1 >= len(args):
                raise ValueError(f"{arg} requires a value.")
            index += 2
            continue
        attached_path = next(
            (
                arg[len(prefix) :]
                for prefix in _GIT_ATTACHED_PATH_OPTION_PREFIXES
                if arg.startswith(prefix)
            ),
            None,
        )
        if attached_path is not None:
            if not attached_path:
                raise ValueError("Git path option requires a path argument.")
            if arg.startswith("--pathspec-from-file="):
                _validate_git_pathspec_file(
                    attached_path,
                    cwd,
                    nul_mode="--pathspec-file-nul" in args,
                )
            else:
                _ensure_process_accessible_path(attached_path, cwd, label="git path argument")
            index += 1
            continue
        attached_short_path = next(
            (
                arg[len(prefix) :]
                for prefix in _GIT_SHORT_ATTACHED_PATH_OPTION_PREFIXES
                if len(arg) > len(prefix) and arg.startswith(prefix)
            ),
            None,
        )
        if attached_short_path is not None:
            _ensure_process_accessible_path(attached_short_path, cwd, label="git path argument")
            index += 1
            continue
        if arg in {"-L", "--line-range"}:
            if index + 1 >= len(args):
                raise ValueError(f"{arg} requires a range and path argument.")
            _validate_git_line_range_path(args[index + 1], cwd)
            index += 2
            continue
        if arg.startswith("-L") and len(arg) > 2:
            _validate_git_line_range_path(arg[2:], cwd)
            index += 1
            continue
        if arg.startswith("-"):
            index += 1
            continue
        _ensure_process_accessible_path(arg, cwd, label="git path argument")
        index += 1


_SED_VALUE_LONG_OPTIONS = ("expression", "file", "line-length")


def _sed_long_option_takes_value(arg: str) -> bool:
    # getopt accepts any unambiguous prefix of a long option name.
    name = arg[2:]
    return bool(name) and "=" not in name and any(option.startswith(name) for option in _SED_VALUE_LONG_OPTIONS)


def _sed_in_place_requested(args: list[str]) -> bool:
    """Detect -i in any spelling sed's getopt accepts before ``--``."""
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            return False
        if arg.startswith("--"):
            # ``--in-place`` is the only long option starting with "i", so
            # every abbreviation (``--i``, ``--in``, ``--in-pla``) selects it.
            if arg[2:3] == "i":
                return True
            if _sed_long_option_takes_value(arg):
                index += 1
            continue
        if not arg.startswith("-") or arg == "-":
            continue
        for position, flag in enumerate(arg[1:], start=1):
            if flag == "i":
                return True
            if flag in {"e", "f", "l"}:
                # The rest of the cluster, or else the next argument, is this
                # option's value and never another option.
                if position == len(arg) - 1:
                    index += 1
                break
    return False


def _sed_sandboxed_args(executable: str, args: list[str]) -> list[str]:
    """Force GNU sed's sandbox, which rejects the r/R/w/W/e commands and the
    s///w and s///e flags.

    Those commands name files or shell commands inside the script text, where
    the path-argument checks cannot see them.  The runtime always prepends
    ``--sandbox`` as the first option, so no later argument (an operand after
    ``--``, an option value, a duplicate) can stand in for it.  A sed without
    ``--sandbox`` fails to start rather than running unsandboxed, except
    macOS's own ``/usr/bin/sed`` (#1129), which has neither the flag nor the
    ``e`` command, and whose r/w files the Seatbelt view confines.
    """
    if Path(executable).name != "sed":
        return args
    if sys.platform == "darwin" and _sandbox_runtime()[1].get("sed") == Path("/usr/bin/sed"):
        # #1129: macOS's BSD sed has no ``--sandbox`` and no ``e`` command;
        # its r/w files are confined by the Seatbelt view like every other open.
        return args
    return ["--sandbox", *args]


# Commands whose argv is screened token by token for registry-protected paths.
_TOKEN_SCREENED_COMMANDS = frozenset({"cat", "ls", "head", "tail", "wc", "grep", "rg", "sed", "find"})


def _argument_token_values(arg: str) -> list[str]:
    """Every string a command could open from one argv token.

    That is the token itself, the value of a ``--long=value`` option, and
    every possible inline value of a short-option cluster (``-nep`` may mean
    ``-n -e p``; ``-nf.vault-key`` may mean ``-n -f .vault-key``). Screening
    all of them avoids modelling each command's option grammar.
    """
    values = [arg]
    if arg.startswith("--"):
        if "=" in arg:
            values.append(arg.split("=", 1)[1])
    elif arg.startswith("-") and len(arg) > 2:
        values.extend(arg[position:] for position in range(2, len(arg)))
    return [value for value in values if value and "\x00" not in value]


def _reject_protected_argument_tokens(args: list[str], cwd: Path) -> None:
    """Refuse any token (operand, assumed pattern or script, or option value)
    that names registry-protected workspace state.

    An existing path gets the full name and registry check; a token that names
    nothing on disk is refused only when the registry itself denies that name,
    so ordinary patterns such as ``token`` stay usable. A pattern spelled
    exactly like a protected file (``grep .vault-key notes``) is refused too;
    write such a pattern differently (for example ``grep '[.]vault-key'``).
    """
    workspace = _workspace_root()
    index = AgentAccessIndex(workspace)
    for arg in args:
        for value in _argument_token_values(arg):
            candidate = Path(value)
            try:
                resolved = (candidate if candidate.is_absolute() else cwd / candidate).resolve()
                resolved.relative_to(workspace)
            except (OSError, RuntimeError, ValueError):
                # Outside the workspace (or unresolvable): the positional path
                # checks below own the workspace-scope refusal.
                continue
            if os.path.lexists(resolved):
                refused = _is_secret_like_workspace_path(resolved, index)
            else:
                refused = index.access(resolved) is AgentWorkspaceAccess.DENIED
            if refused:
                raise ValueError("path argument cannot target secret-like workspace files.")


def _grep_directories_recurse(args: list[str]) -> bool:
    """True when grep's -d/--directories action is recurse, in any spelling."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            return False
        value: str | None = None
        if arg.startswith("--"):
            name, sep, inline = arg[2:].partition("=")
            if len(name) >= 2 and "directories".startswith(name):
                if sep:
                    value = inline
                elif index + 1 < len(args):
                    value = args[index + 1]
        elif arg.startswith("-") and "d" in arg[1:]:
            rest = arg[arg.index("d", 1) + 1 :]
            if rest:
                value = rest
            elif index + 1 < len(args):
                value = args[index + 1]
        if value is not None and value.startswith("rec"):
            return True
        index += 1
    return False


def _is_recursive_long_option(arg: str) -> bool:
    """--recursive / --dereference-recursive, including GNU unique-prefix abbreviations."""
    if not arg.startswith("--"):
        return False
    name = arg[2:].partition("=")[0]
    return len(name) >= 3 and ("recursive".startswith(name) or "dereference-recursive".startswith(name))


def _grep_takes_separate_directories_value(arg: str) -> bool:
    if arg.startswith("--"):
        name = arg[2:]
        return "=" not in name and len(name) >= 2 and "directories".startswith(name)
    # A short cluster whose last flag is d (-d, -nd) takes the next token.
    return arg.startswith("-") and len(arg) >= 2 and arg.endswith("d") and "e" not in arg[1:-1] and "f" not in arg[1:-1]


def _is_directory_operand(raw_path: str, cwd: Path) -> bool:
    candidate = (raw_path or "").strip()
    if not candidate:
        return False
    try:
        return (Path(candidate) if Path(candidate).is_absolute() else (cwd / candidate)).is_dir()
    except OSError:
        return False


def _validate_workspace_scoped_args(executable: str, args: list[str], cwd: Path) -> None:
    _validate_command_specific_args(executable, args, cwd)
    if Path(executable).name in _TOKEN_SCREENED_COMMANDS:
        # Runs after the per-command checks so their specific refusals keep
        # their wording; this pass catches whatever their grammars miss.
        _reject_protected_argument_tokens(args, cwd)


def _validate_command_specific_args(executable: str, args: list[str], cwd: Path) -> None:
    command_name = Path(executable).name

    _reject_network_capable_package_args(command_name, args)

    if command_name == "git":
        _validate_git_workspace_args(args, cwd)
        return

    if command_name in {"python", "python3", "node"}:
        for arg in args:
            if arg == "--":
                break
            if arg.startswith("-"):
                continue
            _ensure_process_accessible_path(arg, cwd, label="script path")
            _reject_network_script_markers((Path(arg) if Path(arg).is_absolute() else (cwd / arg)).resolve())
            break
        return

    if command_name == "find":
        for arg in args:
            if arg in _DANGEROUS_FIND_ACTIONS:
                raise ValueError(f"find action {arg} is blocked in the process runtime.")
        search_path_checked = False
        for arg in args:
            if arg.startswith("-") or arg in {"!", "(", ")"}:
                break
            _ensure_process_search_path(arg, cwd, label="search path")
            search_path_checked = True
        if not search_path_checked:
            _ensure_process_search_path(".", cwd, label="search path")
        return

    if command_name in {"cat", "ls"}:
        for arg in args:
            if arg.startswith("-"):
                continue
            _ensure_process_accessible_path(arg, cwd, label="path argument")
        return

    if command_name in {"head", "tail"}:
        index = 0
        while index < len(args):
            arg = args[index]
            if arg in {"-n", "--lines", "-c", "--bytes"}:
                index += 2
                continue
            if arg.startswith("-"):
                index += 1
                continue
            _ensure_process_accessible_path(arg, cwd, label="path argument")
            index += 1
        return

    if command_name == "wc":
        index = 0
        while index < len(args):
            arg = args[index]
            if arg in {"-L", "--max-line-length"}:
                index += 1
                continue
            if arg.startswith("-"):
                index += 1
                continue
            _ensure_process_accessible_path(arg, cwd, label="path argument")
            index += 1
        return

    if command_name == "sed" and "--sandbox" in args:
        raise ValueError("sed --sandbox is applied by the process runtime; do not pass it.")
    if command_name == "sed" and _sed_in_place_requested(args):
        raise ValueError(
            "sed in-place editing is blocked in the process runtime; use apply_workspace_patch for workspace edits."
        )

    if command_name == "rg" and any(arg.startswith(("--pre", "--hostname-bin")) for arg in args):
        # --pre and --hostname-bin run an arbitrary program.
        raise ValueError("rg --pre and --hostname-bin are blocked in the process runtime.")

    if command_name in {"grep", "rg", "sed"}:
        pattern_consumed = False
        path_argument_checked = False
        recursive_search = command_name == "rg" or any(
            _is_recursive_long_option(arg)
            or (arg.startswith("-") and not arg.startswith("--") and any(flag in arg[1:] for flag in ("r", "R")))
            for arg in args
        ) or (command_name == "grep" and _grep_directories_recurse(args))
        index = 0
        while index < len(args):
            arg = args[index]
            if arg in {"-e", "--regexp"}:
                if index + 1 >= len(args):
                    raise ValueError(f"{arg} requires a value.")
                pattern_consumed = True
                index += 2
                continue
            if arg in {"-f", "--file"}:
                if index + 1 >= len(args):
                    raise ValueError(f"{arg} requires a path argument.")
                _ensure_process_accessible_path(args[index + 1], cwd, label=f"{arg} path")
                pattern_consumed = True
                index += 2
                continue
            if arg.startswith("-f") and arg != "-f" and not arg.startswith("--"):
                _ensure_process_accessible_path(arg[2:], cwd, label="-f path")
                pattern_consumed = True
                index += 1
                continue
            if arg.startswith("-") and not arg.startswith("--"):
                short_flag_operand_index = arg.find("f", 1)
                if 1 <= short_flag_operand_index < len(arg) - 1:
                    _ensure_process_accessible_path(arg[short_flag_operand_index + 1 :], cwd, label="-f path")
                    pattern_consumed = True
                    index += 1
                    continue
            if arg.startswith("--file="):
                _ensure_process_accessible_path(arg.split("=", 1)[1], cwd, label="--file path")
                pattern_consumed = True
                index += 1
                continue
            if command_name == "grep" and _grep_takes_separate_directories_value(arg):
                # -d/--directories ACTION: the next token is the action, not
                # the pattern; recursion was already detected above.
                index += 2
                continue
            if command_name == "grep" and arg in {"--exclude-from"}:
                if index + 1 >= len(args):
                    raise ValueError(f"{arg} requires a path argument.")
                _ensure_process_accessible_path(args[index + 1], cwd, label=f"{arg} path")
                index += 2
                continue
            if command_name == "grep" and arg.startswith("--exclude-from="):
                _ensure_process_accessible_path(arg.split("=", 1)[1], cwd, label="--exclude-from path")
                index += 1
                continue
            if command_name == "rg" and arg in {"--ignore-file"}:
                if index + 1 >= len(args):
                    raise ValueError(f"{arg} requires a path argument.")
                _ensure_process_accessible_path(args[index + 1], cwd, label=f"{arg} path")
                index += 2
                continue
            if command_name == "rg" and arg.startswith("--ignore-file="):
                _ensure_process_accessible_path(arg.split("=", 1)[1], cwd, label="--ignore-file path")
                index += 1
                continue
            if arg.startswith("-"):
                index += 1
                continue
            if not pattern_consumed and command_name in {"grep", "rg", "sed"}:
                pattern_consumed = True
            else:
                # A directory operand to grep or rg is scanned however
                # recursion was requested, so no option spelling can reach
                # protected files beneath it.
                if recursive_search or (command_name in {"grep", "rg"} and _is_directory_operand(arg, cwd)):
                    _ensure_process_search_path(arg, cwd, label="path argument")
                else:
                    _ensure_process_accessible_path(arg, cwd, label="path argument")
                path_argument_checked = True
            index += 1
        if recursive_search and not path_argument_checked:
            _ensure_process_search_path(".", cwd, label="path argument")


def _normalize_timeout_seconds(raw_timeout: int | None) -> int:
    timeout = 30 if raw_timeout is None else int(raw_timeout)
    return max(1, min(timeout, _COMMAND_TIMEOUT_MAX))


def _truncate_output(text: str, *, limit: int = _OUTPUT_CHAR_LIMIT) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n...[truncated]...", True


def _tail_text(path: Path, *, max_chars: int) -> tuple[str, bool]:
    if not path.exists():
        return "", False
    # Never load an unbounded background log into memory. The process profile
    # caps the file itself, and this seek keeps reads bounded even if an older
    # process predates that cap.
    max_bytes = max(1, max_chars * 4)
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            if size > max_bytes:
                stream.seek(-max_bytes, os.SEEK_END)
                data = stream.read(max_bytes).decode("utf-8", errors="replace")
                return "...[truncated]...\n" + data[-max_chars:], True
            data = stream.read().decode("utf-8", errors="replace")
    except OSError:
        return "", False
    if len(data) <= max_chars:
        return data, False
    return "...[truncated]...\n" + data[-max_chars:], True


def _process_launch_argv(executable: str, args: list[str]) -> list[str]:
    """Apply the fixed profile after exec, never in a threaded fork child.

    Every agent command runs in the OS sandbox (#1103): ``executable`` is
    bubblewrap and ``args`` its sandbox argv, so the managed leader keeps the
    bootstrap's PID, session and process group, and ``--sandbox-monitor``
    lets the bwrap monitor survive a group SIGTERM while the target stops.
    """
    argv = [executable, *args]
    if os.name != "posix":
        return argv
    bootstrap = Path(__file__).absolute().with_name("process_limit_bootstrap.py")
    return [sys.executable, "-I", "-S", "-B", str(bootstrap), "--sandbox-monitor",
            str(_PROCESS_CPU_SECONDS), str(_PROCESS_MEMORY_BYTES),
            str(_PROCESS_PID_LIMIT), str(_PROCESS_OUTPUT_BYTES), "--", *argv]


# ---------------------------------------------------------------- OS sandbox (#1103)
#
# ``run_command`` and ``start_process`` run every command in a bubblewrap
# sandbox whose workspace is an OS-enforced view (``execution.process_isolation``,
# ADR-038). There is no unprotected mode: a host that cannot provide the
# sandbox (Windows, a container under another AppArmor profile or without
# the shipped security options, Linux without bwrap or user namespaces)
# answers ``process_isolation_unavailable:<reason>``; macOS runs
# ``run_command`` under Seatbelt instead (#1129).

# Commands may not take the maintenance fence (#1103 design decision): the
# lock file is DENIED inside the process view even though file tools may read it.
_SANDBOX_DENIED_NAMES = frozenset({".seraph-workspace-maintenance.lock"})


def _sandbox_runtime() -> tuple[Any, dict[str, Path]]:
    """(runtime, executables) for the allowlisted commands on this host.

    Resolved per launch (a few ``which`` lookups), so a changed binary or
    version-manager selection changes the runtime identity and re-probes.
    """
    names = sorted(_COMMAND_NAME_ALLOWLIST - {"python", "python3"})
    executables = process_sandbox.resolve_executables(names, _command_env()["PATH"])
    executables = {"python": Path(sys.executable).absolute(), **executables}
    return process_sandbox.process_runtime(executables, interpreter=sys.executable), executables


def _sandbox_posture() -> process_sandbox.ProcessIsolationPosture:
    """The probed sandbox posture (cached per sandbox binary and runtime); never raises a block."""
    if sys.platform not in ("linux", "darwin"):
        # Decided before resolving any runtime: nothing to probe here.
        return process_sandbox.ProcessIsolationPosture(
            "unavailable", reason="platform_unsupported", in_container=process_sandbox.in_container()
        )
    runtime, _executables = _sandbox_runtime()
    hidden, ancestors, trees = process_sandbox.host_probe_inputs(_workspace_root())
    # A fence or shutdown ends a probe network still waiting for pasta's
    # interface (#1130 slice 2): the probe then reports probe_failed, uncached.
    posture = process_sandbox.probe(runtime, hidden_paths=hidden, forbidden_ancestors=ancestors,
                                    forbidden_trees=trees, interrupted=process_runtime_manager.launches_refused)
    if posture.seatbelt:
        return posture  # no network, so no operator allow-list (#1129)
    return _with_operator_allowlist(posture)


def _with_operator_allowlist(
    posture: process_sandbox.ProcessIsolationPosture,
) -> process_sandbox.ProcessIsolationPosture:
    """The probed posture plus the operator allow-list in effect (#1130 slice 3).

    Read from Settings at each call (never probed or cached), so a change
    re-keys the posture digest at once. Only with internet through pasta.
    """
    if not posture.isolated or posture.egress != "pasta":
        return posture
    return process_sandbox.with_allowlist(posture, agent_network_allowlist.effective())


def process_sandbox_report() -> dict[str, Any]:
    """This host's agent-command sandbox posture for status readers; never blocks or raises.

    The native production preflight (#1138) and runtime status read it: an
    unavailable host reports its typed ``process_isolation_unavailable`` code
    and remedy (``platform_unsupported`` on Windows) instead of refusing.
    """
    try:
        posture = _sandbox_posture()
    except Exception:
        logger.warning("Process sandbox probe raised", exc_info=True)
        posture = process_sandbox.ProcessIsolationPosture("unavailable", reason="probe_failed")
    return process_sandbox.host_report(posture)


def _approved_posture_digest() -> str | None:
    """The sandbox posture digest the consumed approval was bound to, if any."""
    from src.extensions.capability_execution import current_approved_context

    context = current_approved_context()
    if not isinstance(context, dict):
        return None
    value = context.get("process_isolation_posture_sha256")
    return value if isinstance(value, str) else None


# #1129: Seatbelt cannot keep a listener on loopback only, so macOS commands
# have no IP network and background processes (servers) are refused until a
# backend-owned loopback forwarder exists.
_SEATBELT_START_PROCESS_REASON = "macos_listeners_not_supported"


def _tool_refusal(
    posture: process_sandbox.ProcessIsolationPosture,
    tool: str,
    *,
    forward_loopback: bool = False,
) -> str | None:
    """The typed reason this tool cannot run under an isolated posture, or None."""
    if tool == "start_process":
        return process_sandbox.macos_listener_dispatch(posture, forward_loopback=forward_loopback)
    return None


def _require_sandbox_posture(
    tool: str = "run_command",
    *,
    forward_loopback: bool = False,
) -> process_sandbox.ProcessIsolationPosture:
    """Fail closed unless the OS sandbox is available, runs ``tool`` and matches the approval."""
    posture = _sandbox_posture()
    if not posture.isolated:
        raise process_sandbox.blocked(posture.reason or "probe_failed")
    refusal = _tool_refusal(posture, tool, forward_loopback=forward_loopback)
    if refusal is not None:
        raise process_sandbox.blocked(refusal)
    approved = _approved_posture_digest()
    if approved is not None and approved != posture.digest:
        raise process_sandbox.ProcessIsolationBlocked(
            process_sandbox.POSTURE_CHANGED,
            "the sandbox posture changed after approval; request the command again",
        )
    return posture


def _sandbox_view_policy() -> tuple[Path, list[tuple[str, str]], Callable[[str], str]]:
    try:
        root, protected, access = agent_workspace_view_policy(_workspace_root())
    except WorkspaceStateError as exc:
        raise process_sandbox.blocked("workspace_view_unsafe:root_unbindable") from exc
    entries = {logical: item.value for logical, item in protected}
    for name in _SANDBOX_DENIED_NAMES:
        entries[name] = process_sandbox.DENIED

    def access_for(logical: str) -> str:
        if logical in _SANDBOX_DENIED_NAMES:
            return process_sandbox.DENIED
        return access(logical).value

    return root, sorted(entries.items()), access_for


def _build_sandbox_view(root: Path, protected: list[tuple[str, str]], access_for: Callable[[str], str]) -> Any:
    """This platform's workspace view: bwrap binds on Linux, Seatbelt path rules on macOS (#1129)."""
    if sys.platform == "darwin":
        return process_seatbelt.build_seatbelt_view(root, protected, access_for)
    return process_sandbox.build_workspace_view(root, protected, access_for)


def _sandbox_protected_counts() -> dict[str, int]:
    try:
        _root, protected, _access = _sandbox_view_policy()
    except ValueError:
        return {}
    return {
        "denied": sum(1 for _, access in protected if access == process_sandbox.DENIED),
        "read_only": sum(1 for _, access in protected if access == process_sandbox.READ_ONLY),
    }


@dataclass
class _PreparedSandbox:
    launch: Any  # process_sandbox.SandboxLaunch, or process_seatbelt.SeatbeltLaunch on macOS
    env: dict[str, str]
    view_summary: dict[str, Any]


def _prepare_sandbox(
    executable: str,
    args: list[str],
    cwd: Path,
    worker_root: Path,
    *,
    network: Callable[[], process_sandbox.AgentNetwork] | None,
    session_scoped: bool,
    posture: process_sandbox.ProcessIsolationPosture,
    forwarded_socket: Path | None = None,
    network_mode: Literal["joined", "none"] = "joined",
) -> _PreparedSandbox:
    """Build this launch's workspace view and argv (bootstrap -> bwrap -> guard -> target).

    ``network`` resolves the launch's agent network (#1130); it is called on
    the launcher thread right before the fork, which then joins it. Passing
    ``network_mode="none"`` with ``network=None`` requests an offline
    ``--unshare-net`` namespace with no agent network handle.
    """
    if network_mode not in ("joined", "none"):
        raise ValueError("network_mode must be 'joined' or 'none'")
    if posture.seatbelt:
        prepared = _prepare_seatbelt(
            executable,
            args,
            cwd,
            worker_root,
            session_scoped=session_scoped,
            posture=posture,
            forwarded_socket=forwarded_socket,
        )
        setattr(prepared.launch, "network_mode", network_mode)
        return prepared
    if network_mode == "joined" and network is None:
        raise process_sandbox.blocked("agent_network_failed", "the launch names no agent network")
    root, protected, access_for = _sandbox_view_policy()
    # Only the probed runtime is bound read-only. Nothing is derived from
    # agent-writable state (a workspace .venv's pyvenv.cfg, a worker root):
    # a workspace venv runs when its base interpreter is the bound runtime.
    runtime, executables = _sandbox_runtime()
    view = process_sandbox.build_workspace_view(root, protected, access_for)
    try:
        launch = process_sandbox.sandbox_launch(
            [executable, *args],
            posture=posture,
            runtime=runtime,
            view=view,
            cwd=cwd,
            writable=(worker_root,),
            network=network_mode,
        )
    except BaseException:
        view.close()
        raise
    launch.argv = _process_launch_argv(launch.argv[0], launch.argv[1:])
    launch.network = None if network_mode == "none" else network
    setattr(launch, "network_mode", network_mode)
    env = _command_env(worker_root=worker_root, path=process_sandbox.sandbox_path(executables))
    summary = {
        **view.summary(),
        "process_isolation": "bwrap_userns_workspace_view",
        **posture.network_fields(),
        "agent_network_scope": "none" if network_mode == "none" else ("session" if session_scoped else "unscoped"),
        "host_paths_outside_workspace_visible": False,
        "workspace_view_stale_inode_note": process_sandbox.STALE_INODE_NOTE,
    }
    return _PreparedSandbox(launch=launch, env=env, view_summary=summary)


def _prepare_seatbelt(
    executable: str,
    args: list[str],
    cwd: Path,
    worker_root: Path,
    *,
    session_scoped: bool,
    posture: process_sandbox.ProcessIsolationPosture,
    forwarded_socket: Path | None = None,
) -> _PreparedSandbox:
    """macOS (#1129): this launch's Seatbelt profile and argv (bootstrap -> supervisor -> sandbox-exec -> guard).

    There is no network to resolve: macOS commands have no IP network; when
    ``forwarded_socket`` is provided (#1684), Seatbelt admits ONLY that single
    private Unix socket and the child receives it via ``SERAPH_FORWARDED_SOCKET``.
    """
    root, protected, access_for = _sandbox_view_policy()
    runtime, executables = _sandbox_runtime()
    view = process_seatbelt.build_seatbelt_view(root, protected, access_for)
    try:
        launch = process_seatbelt.launch(
            [executable, *args],
            interpreter=runtime.interpreter,
            runtime=runtime.read_only_paths,
            view=view,
            worker_root=worker_root,
            forwarded_socket=forwarded_socket,
        )
    except process_seatbelt.SeatbeltUnrepresentable:
        raise process_sandbox.blocked("workspace_view_unsafe:path_unrepresentable") from None
    try:
        launch.argv = _process_launch_argv(launch.argv[0], launch.argv[1:])
        env = _command_env(worker_root=worker_root, path=process_sandbox.sandbox_path(executables))
        if forwarded_socket is not None:
            env[macos_socket_forwarder.FORWARDED_SOCKET_ENV_VAR] = str(forwarded_socket)
    except BaseException:
        # Nothing was forked: the launch's token goes with it.
        launch.close()
        launch.token.remove()
        raise
    summary = {
        **view.summary(),
        "process_isolation": process_seatbelt.CLAIM,
        **posture.network_fields(),
        "agent_network_scope": "session" if session_scoped else "unscoped",
        "host_paths_outside_workspace_visible": False,
    }
    return _PreparedSandbox(launch=launch, env=env, view_summary=summary)


class _LauncherThread:
    """One long-lived thread that forks every sandbox (#1103).

    bubblewrap's ``--die-with-parent`` is PR_SET_PDEATHSIG, which fires when
    the *thread* that forked the child exits, not the process.  Tool calls
    run on short-lived worker threads, so forking there would kill a
    background ``start_process`` sandbox as soon as its launching call
    returned.  This daemon thread never exits while the backend runs, so a
    sandbox dies with the backend and not before.
    """

    def __init__(self) -> None:
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()

    def run(self, function: Callable[[], Any]) -> Any:
        if threading.current_thread() is self._thread:
            return function()
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="seraph-process-launcher", daemon=True)
                self._thread.start()
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._queue.put((function, future))
        return future.result()

    def _loop(self) -> None:
        while True:
            function, future = self._queue.get()
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(function())
            except BaseException as exc:  # handed back to the caller
                future.set_exception(exc)


_launcher = _LauncherThread()


def _spawn_sandboxed(
    argv: list[str],
    *,
    network: Callable[[], process_sandbox.AgentNetwork] | None,
    pass_fds: list[int],
    seatbelt_token: Any = None,
    network_mode: Literal["joined", "none"] = "joined",
    **kwargs: Any,
) -> subprocess.Popen[Any]:
    """The one sandbox launch site: forked on the launcher thread (``--die-with-parent``).

    The launch's agent network (#1130) is resolved in the same launcher job,
    right before the fork, so its held namespace fds cannot be released in
    between (a network stop runs on this thread too). On macOS (#1129) the
    leader is the Seatbelt supervisor, and the launch's token is kept on the
    ``Popen`` so every stop can find the launch's processes. When
    ``network_mode == "none"`` on Linux, bwrap already carries
    ``--unshare-net`` and forks directly without joining an agent network.
    """
    if seatbelt_token is not None:
        if network_mode == "joined" and network is None:
            raise process_sandbox.blocked("agent_network_failed", "the launch names no agent network")
        return _launcher.run(
            lambda: _fork_seatbelt(argv, None if network is None else network(), pass_fds, seatbelt_token, kwargs)
        )
    if network_mode == "none":
        return _launcher.run(lambda: _fork_offline(argv, pass_fds, kwargs))
    if network is None:
        raise process_sandbox.blocked("agent_network_failed", "the launch names no agent network")
    return _launcher.run(lambda: _fork_into_network(argv, network(), pass_fds, kwargs))


def _fork_offline(
    argv: list[str],
    pass_fds: list[int],
    kwargs: dict[str, Any],
) -> subprocess.Popen[Any]:
    """Fork the bootstrap -> bwrap (--unshare-net) offline leader (launcher thread only)."""
    if argv[5:6] != ["--sandbox-monitor"] or Path(argv[4]).name != "process_limit_bootstrap.py":
        raise ValueError("a sandbox launch starts with the process bootstrap")
    return subprocess.Popen(argv, pass_fds=pass_fds, **kwargs)


def _fork_seatbelt(
    argv: list[str],
    _network: None,
    pass_fds: list[int],
    token: Any,
    kwargs: dict[str, Any],
) -> subprocess.Popen[Any]:
    """Fork the bootstrap -> Seatbelt supervisor leader (launcher thread only)."""
    if argv[5:6] != ["--sandbox-monitor"] or Path(argv[4]).name != "process_limit_bootstrap.py":
        raise ValueError("a sandbox launch starts with the process bootstrap")
    process = subprocess.Popen(argv, pass_fds=pass_fds, **kwargs)
    process._seraph_seatbelt_token = token  # type: ignore[attr-defined]
    return process


def _fork_into_network(
    argv: list[str],
    network: process_sandbox.AgentNetwork,
    pass_fds: list[int],
    kwargs: dict[str, Any],
) -> subprocess.Popen[Any]:
    """Fork the bootstrap with ``--join-netns`` for ``network`` (launcher thread only)."""
    # ``_process_launch_argv``: interpreter, -I, -S, -B, bootstrap, --sandbox-monitor, ...
    if argv[5:6] != ["--sandbox-monitor"] or Path(argv[4]).name != "process_limit_bootstrap.py":
        raise ValueError("a sandbox launch starts with the process bootstrap")
    # The guard is bound to this network's namespace inode, so a launch that
    # ends up in any other network (or none) is refused inside the sandbox.
    joined = process_sandbox.bind_guard_network(
        [*argv[:6], *process_sandbox.join_bootstrap_args(network), *argv[6:]], network.netns_inode
    )
    process = subprocess.Popen(joined, pass_fds=[*pass_fds, *network.join_fds()], **kwargs)
    network.has_live_members()  # drops exited members (never reaps), so the list stays bounded
    network.members.append(process)
    return process


class _SandboxStartupFailed(Exception):
    """bwrap or the guard stopped before the target ran; never a command result."""

    def __init__(self, reason: str, diagnostic: str):
        super().__init__(reason)
        self.reason = reason
        self.diagnostic = diagnostic


def _sandbox_startup_failure(reason: str, diagnostic: str) -> process_sandbox.ProcessIsolationBlocked:
    """Map a launch that never reached the guard's sentinel to its typed block."""
    if reason.startswith(("workspace_view_mismatch:", "agent_network_mismatch:")):
        return process_sandbox.blocked(reason)
    if sys.platform == "darwin":
        # #1129: sandbox-exec or the supervisor stopped before the guard's
        # report (a profile the system refused, a supervisor that could not
        # start). The host is re-probed on the next command.
        process_sandbox.clear_probe_cache()
        lines = [line.strip() for line in diagnostic.splitlines()
                 if line.strip().startswith(("sandbox-exec:", "seatbelt_"))]
        return process_sandbox.blocked(reason, lines[-1][:240] if lines else "")
    if "process_network_join_failed" in diagnostic:
        # The bootstrap could not enter the agent network (#1130); nothing ran,
        # and it never continues in the backend's network.
        process_sandbox.clear_probe_cache()
        return process_sandbox.blocked("agent_network_failed")
    if "Race condition" in diagnostic:
        # bwrap re-checks each fd bind's inode after mounting.
        return process_sandbox.blocked("workspace_view_unsafe:entry_changed_during_launch")
    # The host may have changed under the cached probe; re-probe next time.
    process_sandbox.clear_probe_cache()
    typed = process_sandbox.classify_startup_failure(diagnostic)
    code = reason if typed == "probe_failed" else f"{reason}:{typed}"
    # bwrap's own diagnostic line; never command output, because the guard
    # had not reported and the target never ran.
    bwrap_lines = [line.strip() for line in diagnostic.splitlines() if line.strip().startswith("bwrap:")]
    return process_sandbox.blocked(code, bwrap_lines[-1][:240] if bwrap_lines else "")


def _stop_unregistered_child(popen: subprocess.Popen[Any], identity: _ProcessLeaderIdentity | None) -> bool:
    """Stop and reap a launched child the manager never registered; True when proven stopped.

    The verified group kill when the leader's identity is known; otherwise the
    leader itself (an unreaped Popen's PID cannot be recycled), whose death
    tears the sandbox down (``--die-with-parent`` and the pid namespace).
    """
    try:
        if identity is not None:
            termination = _kill_process_group(
                popen, leader_identity=identity,
                descendant_identities=_snapshot_process_descendants(popen, identity),
            )
            return _termination_cleanup_status(termination)[0] == "stopped"
        if popen.poll() is None:
            popen.kill()
        popen.wait()
        # #1129: on macOS the leader's death does not end its sandbox; the token kill does.
        return _seatbelt_members_remaining(popen) == 0
    except Exception:
        logger.exception("Failed to stop an unregistered process-tool child %s", popen.pid)
        return False


_FENCE_STOPPED_MESSAGE = "workspace maintenance stopped this command before it started; nothing ran."
_SESSION_STOPPED_MESSAGE = "session cleanup stopped this process before it started; nothing ran."
_READ_ONLY_LEVEL_HINT = (
    "(note: the workspace top level, artifacts/ and artifacts/mail/ are read-only for commands; "
    "write inside a subfolder or use the file tools)"
)


def _display_command(argv: list[str]) -> str:
    return shlex.join(argv)


def _parse_forward_loopback(raw_value: Any) -> bool:
    if raw_value is None:
        return False
    if not isinstance(raw_value, bool):
        raise ValueError(f"forward_loopback must be a boolean, got {raw_value!r}.")
    return raw_value


def _parse_forward_port(raw_port: Any) -> int:
    if raw_port is None or raw_port == "":
        return 0
    if isinstance(raw_port, bool) or not isinstance(raw_port, int):
        raise macos_socket_forwarder.LoopbackForwarderError(
            macos_socket_forwarder.LoopbackForwarderErrorCode.INVALID_PORT,
            f"forward_port must be an integer between 0 and 65535, got {raw_port!r}",
        )
    return raw_port


def _sanitized_process_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    args = _parse_args_json(str(arguments.get("args_json", "") or ""))
    forward_loopback = arguments.get("forward_loopback")
    forward_enabled = forward_loopback is True
    payload = {
        "command": str(arguments.get("command", "") or "").strip() or None,
        "arg_count": len(args),
        "cwd": str(arguments.get("cwd", "") or "").strip() or ".",
        "timeout_seconds": arguments.get("timeout_seconds"),
        "process_id": str(arguments.get("process_id", "") or "").strip() or None,
        "max_chars": arguments.get("max_chars"),
        "force": bool(arguments.get("force", False)),
        "forward_loopback": True if forward_enabled else None,
        "forward_port": arguments.get("forward_port") if forward_enabled else None,
    }
    return {key: value for key, value in payload.items() if value not in {None, ""}}


def _process_approval_context(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    persistent_background_execution: bool,
) -> dict[str, Any]:
    worker_scope = "per_process" if persistent_background_execution else "per_invocation"
    trust_partition = "session_disposable_worker" if persistent_background_execution else "invocation_disposable_worker"
    context = {
        "risk_level": get_tool_risk_level(tool_name),
        "execution_boundaries": get_tool_execution_boundaries(tool_name),
        "accepts_secret_refs": False,
        "command_allowlist_enforced": True,
        "workspace_scoped_paths_only": True,
        "secret_like_path_arguments_blocked": True,
        "recursive_secret_like_search_paths_blocked": True,
        "dangerous_find_actions_blocked": True,
        "script_network_client_markers_blocked": True,
        "arbitrary_workspace_executables": False,
        "runtime_log_storage": "temp_runtime_outside_workspace",
        "runtime_worker_storage": "temp_runtime_outside_workspace",
        "disposable_worker_runtime": True,
        "worker_scope": worker_scope,
        "trust_partition": trust_partition,
        "persistent_background_execution": persistent_background_execution,
    }
    if tool_name in {"start_process", "list_processes", "read_process_output", "stop_process"}:
        context["session_process_partition"] = True
    if tool_name in {"start_process", "stop_process"}:
        context["confirmation_scope"] = "background_process_lifecycle"
    elif tool_name in {"list_processes", "read_process_output"}:
        context["confirmation_scope"] = "process_visibility"
    else:
        context["confirmation_scope"] = "bounded_command_execution"
    if tool_name in {"run_command", "start_process"}:
        context["command"] = _sanitized_process_arguments(arguments).get("command")
        context.update(
            _sandbox_approval_context(
                tool_name,
                forward_loopback=arguments.get("forward_loopback") is True,
            )
        )
    return context


def _sandbox_approval_context(tool_name: str, *, forward_loopback: bool = False) -> dict[str, Any]:
    """Sandbox posture bound into the approval fingerprint (#1103).

    A posture change after approval changes the fingerprint, so the earlier
    approval no longer matches; the manager also compares the consumed
    approval's digest at launch (``process_isolation_posture_changed``).
    """
    posture = _sandbox_posture()
    if not posture.isolated:
        return {"process_isolation_variant": posture.variant,
                "process_isolation_unavailable_reason": posture.reason}
    counts = _sandbox_protected_counts()
    # #1130: the agent network's fields are part of the posture digest
    # (``approval_fields``); the scope only changes the wording.
    session_scoped = get_current_session_id() is not None
    return {
        **posture.approval_fields(),
        "workspace_view": "os_enforced",
        "workspace_view_read_only_levels": [".", "artifacts", "artifacts/mail"],
        "host_paths_outside_workspace_visible": False,
        "agent_network_scope": "session" if session_scoped else "unscoped",
        "approval_notes": process_sandbox.approval_lines(tool_name, counts, session_scoped=session_scoped,
                                                         internet_note=posture.internet_note,
                                                         allowlist_note=posture.allowlist_note,
                                                         seatbelt=posture.seatbelt,
                                                         forwarded_loopback=forward_loopback),
    }


# The approval admission (#1399 review): an approved run_command/start_process
# is checked inside the approval's consuming transaction, so a refusal there
# leaves the approval approved and unconsumed (as #1389 did for execute_code).
_ADMITTED_KEY = "process_sandbox_admitted"


def process_call_admission(arguments: dict[str, Any], tool: str = "run_command") -> Callable[[], None]:
    """The admission of one ``run_command``/``start_process`` call (``get_capability_admission``).

    Runs every refusal that can be decided before the child: argument
    validation, the host posture, the launch fence, the workspace view (built
    and released) and, last, the ``seraph.sandbox.v1`` seam. An admitted
    call is marked in its invocation's admission scope, so the manager does
    not ask the seam again. What can still refuse after admission is only
    what can change between the two moments: a posture change, maintenance
    starting, or a view entry changed (rebuilt at launch).
    """
    from src.tools.approval import current_admission_scope

    scope = current_admission_scope()

    def admit() -> None:
        _executable, _args, cwd = _normalize_command_invocation(
            command=str(arguments.get("command", "") or "").strip(),
            args_json=str(arguments.get("args_json", "") or ""),
            cwd=str(arguments.get("cwd", "") or ""),
        )
        del cwd
        forward_loopback = _parse_forward_loopback(arguments.get("forward_loopback", False))
        if tool == "start_process" and forward_loopback:
            port = _parse_forward_port(arguments.get("forward_port", 0))
            macos_socket_forwarder.validate_loopback_bind(macos_socket_forwarder.LOOPBACK_HOST, port)
            posture = _require_sandbox_posture(tool, forward_loopback=True)
            if not posture.seatbelt:
                raise ValueError("forward_loopback is only supported on macOS Seatbelt.")
        else:
            _require_sandbox_posture(tool)
        if process_runtime_manager.launches_refused():
            raise ValueError("workspace maintenance is in progress; agent commands are temporarily unavailable.")
        root, protected, access_for = _sandbox_view_policy()
        _build_sandbox_view(root, protected, access_for).close()
        from src.runtime_plugins.sandbox_seam import require_sandbox
        require_sandbox()
        if scope is not None:
            scope[_ADMITTED_KEY] = True

    return admit


def _require_sandbox_unless_admitted() -> None:
    """The seam's one check of a call no wrapper admitted, made right before the child exists."""
    from src.tools.approval import current_admission_scope

    scope = current_admission_scope()
    if scope is not None and scope.pop(_ADMITTED_KEY, False):
        return
    from src.runtime_plugins.sandbox_seam import require_sandbox
    require_sandbox()


def _sandbox_preflight_error(
    tool: str = "run_command",
    *,
    arguments: dict[str, Any] | None = None,
) -> str | None:
    """The typed block to answer before any approval is created, or None."""
    try:
        forward_loopback = _parse_forward_loopback((arguments or {}).get("forward_loopback", False))
    except ValueError as exc:
        return f"Error: {exc}"
    posture = _sandbox_posture()
    if posture.isolated:
        if tool == "start_process" and forward_loopback and not posture.seatbelt:
            return "Error: forward_loopback is only supported on macOS Seatbelt."
        refusal = _tool_refusal(posture, tool, forward_loopback=forward_loopback)
        if refusal is not None:
            return f"Error: {process_sandbox.blocked(refusal)}"
        if tool == "start_process" and forward_loopback:
            try:
                port = _parse_forward_port((arguments or {}).get("forward_port", 0))
                macos_socket_forwarder.validate_loopback_bind(macos_socket_forwarder.LOOPBACK_HOST, port)
            except macos_socket_forwarder.LoopbackForwarderError as exc:
                return f"Error: {exc}"
        return None
    return f"Error: {process_sandbox.blocked(posture.reason or 'probe_failed')}"


@dataclass(frozen=True)
class _ProcessLeaderIdentity:
    pid: int
    process_group_id: int
    start_time: int


@dataclass(frozen=True)
class _ProcessTreeEntry:
    pid: int
    parent_pid: int
    process_group_id: int
    start_time: int
    state: str


@dataclass(frozen=True)
class _ProcessDescendantIdentity:
    pid: int
    process_group_id: int
    start_time: int


@dataclass(frozen=True)
class _GroupTerminationResult:
    process_group_id: int | None
    ownership_verified: bool
    group_signal_sent: bool
    group_signal_failed: bool
    group_missing: bool
    parent_reaped: bool
    descendant_identities: tuple[_ProcessDescendantIdentity, ...] | None
    # #1129 (macOS): processes of the launch's Seatbelt token still alive
    # after the token kill (None: unknown). Always 0 on Linux, where the pid
    # namespace ends with its sandbox.
    sandbox_members_remaining: int | None = 0


def _darwin_process_stat(pid: int) -> _ProcessTreeEntry | None:
    """``_read_process_stat`` on macOS (``proc_pidinfo``); None for a gone process or a zombie."""
    try:
        info = seatbelt_supervisor.bsd_info(pid)
    except OSError:
        return None
    if info is None:
        return None
    parent_pid, process_group_id, status, start_time, _uid = info
    return _ProcessTreeEntry(pid=pid, parent_pid=parent_pid, process_group_id=process_group_id,
                             start_time=start_time, state="Z" if status == seatbelt_supervisor.SZOMB else "S")


def _darwin_process_entries() -> dict[int, _ProcessTreeEntry] | None:
    try:
        pids = seatbelt_supervisor.list_pids()
    except OSError:
        return None
    entries: dict[int, _ProcessTreeEntry] = {}
    for pid in pids:
        entry = _darwin_process_stat(pid)
        if entry is not None:
            entries[pid] = entry
    return entries


def _seatbelt_members_remaining(process: subprocess.Popen[Any]) -> int | None:
    """Kill every process of a Seatbelt launch's token (#1129); how many are still found (None: unknown).

    A command that double-forks and calls ``setsid`` leaves the process group
    the group kill reaches; it never leaves its sandbox, which the token finds.
    """
    token = getattr(process, "_seraph_seatbelt_token", None)
    if token is None:
        return 0
    try:
        return token.kill_members()
    except OSError:
        logger.warning("The Seatbelt token scan of process %s failed", process.pid, exc_info=True)
        return None


def _read_process_stat(pid: int) -> _ProcessTreeEntry | None:
    """Read the process identity fields needed for a bounded descendant scan."""
    if sys.platform == "darwin":
        return _darwin_process_stat(pid)
    try:
        stat_text = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    closing_paren = stat_text.rfind(")")
    if closing_paren < 0:
        return None
    fields = stat_text[closing_paren + 2 :].split()
    # After comm, state is field 0, ppid field 1, process-group ID field 2,
    # and kernel start time (field 22 in /proc documentation) is field 19.
    if len(fields) <= 19:
        return None
    try:
        parent_pid = int(fields[1])
        process_group_id = int(fields[2])
        start_time = int(fields[19])
    except (IndexError, ValueError):
        return None
    # Kernel threads report process-group ID 0.  Retain those entries in a
    # complete scan so their expected, non-descendant presence does not make
    # every ordinary user-process snapshot permanently unknown.
    if parent_pid < 0 or process_group_id < 0 or start_time < 0:
        return None
    return _ProcessTreeEntry(
        pid=pid,
        parent_pid=parent_pid,
        process_group_id=process_group_id,
        start_time=start_time,
        state=fields[0],
    )


def _read_process_identity(pid: int) -> _ProcessLeaderIdentity | None:
    """Read the Linux process start time and process group for a leader PID."""
    entry = _read_process_stat(pid)
    if entry is None:
        return None
    return _ProcessLeaderIdentity(
        pid=pid,
        process_group_id=entry.process_group_id,
        start_time=entry.start_time,
    )


def _capture_process_identity(process: subprocess.Popen[Any]) -> _ProcessLeaderIdentity | None:
    """Bound the launch race while waiting for the leader's /proc record."""
    for attempt in range(_PROCESS_IDENTITY_RETRY_ATTEMPTS):
        identity = _read_process_identity(process.pid)
        if identity is not None:
            return identity
        if process.poll() is not None or attempt + 1 == _PROCESS_IDENTITY_RETRY_ATTEMPTS:
            break
        time.sleep(_PROCESS_IDENTITY_RETRY_DELAY_SECONDS)
    return None


def _verified_process_group_id(
    process: subprocess.Popen[Any],
    leader_identity: _ProcessLeaderIdentity | None,
) -> int | None:
    """Return the group only while the original leader identity still owns it."""
    if leader_identity is None or leader_identity.pid != process.pid:
        return None
    # Popen.poll() also reaps a zombie leader.  A reaped/exited leader can no
    # longer prove ownership of a retained PGID, even if /proc still exposes a
    # short-lived zombie record with the same start time.
    if process.poll() is not None:
        return None
    current_identity = _read_process_identity(process.pid)
    if current_identity is None:
        return None
    if (
        current_identity.start_time != leader_identity.start_time
        or current_identity.process_group_id != leader_identity.process_group_id
    ):
        return None
    return current_identity.process_group_id


def _snapshot_process_descendants(
    process: subprocess.Popen[Any],
    leader_identity: _ProcessLeaderIdentity | None,
) -> tuple[_ProcessDescendantIdentity, ...] | None:
    """Capture descendant PID/start-time identities immediately before stop.

    A process-group scan cannot see a child that calls ``setsid``.  This
    bounded process-tree snapshot lets cleanup check those children after the
    original group is signaled.  Any incomplete scan is treated as unknown so
    a disappearing ``/proc`` entry cannot turn into a false success receipt.
    """
    if _verified_process_group_id(process, leader_identity) is None:
        return None
    if sys.platform == "darwin":
        return _darwin_snapshot_descendants(process, leader_identity)
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return None

    for attempt in range(_PROCESS_IDENTITY_RETRY_ATTEMPTS):
        try:
            entries = tuple(proc_root.iterdir())
        except OSError:
            return None
        process_entries: dict[int, _ProcessTreeEntry] = {}
        complete = True
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            try:
                pid = int(entry.name)
            except ValueError:
                complete = False
                continue
            stat_entry = _read_process_stat(pid)
            if stat_entry is None:
                # A proc entry can disappear between the directory listing
                # and stat read.  Treat that race as gone; keep the snapshot
                # unknown only when the PID is still live but unreadable.
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    complete = False
                except OSError:
                    continue
                else:
                    complete = False
                continue
            process_entries[pid] = stat_entry

        root_entry = process_entries.get(process.pid)
        if root_entry is None:
            return None
        if (
            root_entry.start_time != leader_identity.start_time
            or root_entry.process_group_id != leader_identity.process_group_id
        ):
            return None
        if not complete:
            if attempt + 1 == _PROCESS_IDENTITY_RETRY_ATTEMPTS:
                return None
            time.sleep(_PROCESS_IDENTITY_RETRY_DELAY_SECONDS)
            continue

        children_by_parent: dict[int, list[_ProcessTreeEntry]] = {}
        for stat_entry in process_entries.values():
            children_by_parent.setdefault(stat_entry.parent_pid, []).append(stat_entry)
        descendants: list[_ProcessDescendantIdentity] = []
        pending = [process.pid]
        seen = {process.pid}
        while pending:
            parent_pid = pending.pop()
            for child in children_by_parent.get(parent_pid, []):
                if child.pid in seen:
                    continue
                seen.add(child.pid)
                descendants.append(
                    _ProcessDescendantIdentity(
                        pid=child.pid,
                        process_group_id=child.process_group_id,
                        start_time=child.start_time,
                    )
                )
                pending.append(child.pid)
        return tuple(sorted(descendants, key=lambda item: item.pid))
    return None


def _darwin_snapshot_descendants(
    process: subprocess.Popen[Any],
    leader_identity: _ProcessLeaderIdentity,
) -> tuple[_ProcessDescendantIdentity, ...] | None:
    """``_snapshot_process_descendants`` on macOS: the same parent-PID walk over ``proc_pidinfo``."""
    process_entries = _darwin_process_entries()
    if process_entries is None:
        return None
    root_entry = process_entries.get(process.pid)
    if root_entry is None or (root_entry.start_time, root_entry.process_group_id) != (
            leader_identity.start_time, leader_identity.process_group_id):
        return None
    children_by_parent: dict[int, list[_ProcessTreeEntry]] = {}
    for stat_entry in process_entries.values():
        children_by_parent.setdefault(stat_entry.parent_pid, []).append(stat_entry)
    descendants: list[_ProcessDescendantIdentity] = []
    pending = [process.pid]
    seen = {process.pid}
    while pending:
        for child in children_by_parent.get(pending.pop(), []):
            if child.pid in seen:
                continue
            seen.add(child.pid)
            descendants.append(_ProcessDescendantIdentity(pid=child.pid, process_group_id=child.process_group_id,
                                                          start_time=child.start_time))
            pending.append(child.pid)
    return tuple(sorted(descendants, key=lambda item: item.pid))


def _signal_verified_process_group(
    process: subprocess.Popen[Any],
    *,
    leader_identity: _ProcessLeaderIdentity | None,
    signal_number: signal.Signals,
) -> tuple[int | None, bool, bool, bool, bool]:
    """Signal a group only after checking the original leader identity."""
    group_id = _verified_process_group_id(process, leader_identity)
    if group_id is None:
        return None, False, False, False, False
    try:
        os.killpg(group_id, signal_number)
    except ProcessLookupError:
        # The group disappeared after the ownership check; no unverified PID
        # can be reused here, and the caller can report a safe empty group.
        return group_id, True, False, False, True
    except (AttributeError, PermissionError, OSError):
        return group_id, True, False, True, False
    return group_id, True, True, False, False


def _kill_parent_if_verified(
    process: subprocess.Popen[Any],
    leader_identity: _ProcessLeaderIdentity | None,
) -> bool:
    """Kill the parent only when the same leader identity is still present."""
    if process.poll() is not None or _verified_process_group_id(process, leader_identity) is None:
        return False
    try:
        process.kill()
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def _delete_runtime_dir(path: Path) -> bool:
    """Remove a runtime directory tree; never follows a symlink (#1399 re-review S3).

    Every entry is classified with ``lstat``: a symlink (to a directory or
    anything else) is unlinked itself, never its target.
    """
    try:
        top = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        logger.debug("Failed to inspect runtime directory %s", path, exc_info=True)
        return False
    if not stat.S_ISDIR(top.st_mode):
        try:
            os.unlink(path)
            return True
        except OSError:
            logger.debug("Failed to delete runtime entry %s", path, exc_info=True)
            return False
    removed = True
    for current, directories, files in os.walk(path, topdown=False, followlinks=False):
        for name in [*files, *directories]:
            candidate = os.path.join(current, name)
            try:
                if stat.S_ISDIR(os.lstat(candidate).st_mode):
                    os.rmdir(candidate)
                else:
                    os.unlink(candidate)
            except FileNotFoundError:
                continue
            except OSError:
                removed = False
                logger.debug("Failed to delete runtime artifact %s", candidate, exc_info=True)
    try:
        os.rmdir(path)
    except OSError:
        removed = False
        logger.debug("Failed to delete runtime directory %s", path, exc_info=True)
    return removed


def _kill_process_group(
    process: subprocess.Popen[Any],
    *,
    leader_identity: _ProcessLeaderIdentity | None,
    descendant_identities: tuple[_ProcessDescendantIdentity, ...] | None,
    wait_timeout: float = _PROCESS_STOP_WAIT_SECONDS,
) -> _GroupTerminationResult:
    """Stop a command and every same-group child within a bound.

    The original leader's Linux start time and current process-group ID are
    checked immediately before every group signal.  If the leader exited or
    its identity cannot be read, the group is unverifiable and no signal is
    sent.  A bounded wait/retry keeps a broken child from hanging cleanup, but
    the caller must retain a handle when ownership is unknown or signaling
    fails.  A descendant that calls ``setsid`` intentionally escapes this
    process-group boundary.
    """
    group_id, ownership_verified, group_signal_sent, group_signal_failed, group_missing = (
        _signal_verified_process_group(
            process,
            leader_identity=leader_identity,
            signal_number=signal.SIGKILL,
        )
    )
    if process.poll() is None:
        _kill_parent_if_verified(process, leader_identity)

    try:
        process.wait(timeout=max(0.01, float(wait_timeout)))
    except subprocess.TimeoutExpired:
        # Recheck ownership before the second KILL; never reuse a stale PGID.
        (
            retry_group_id,
            retry_verified,
            retry_sent,
            retry_failed,
            retry_missing,
        ) = _signal_verified_process_group(
            process,
            leader_identity=leader_identity,
            signal_number=signal.SIGKILL,
        )
        group_id = group_id or retry_group_id
        ownership_verified = ownership_verified or retry_verified
        group_signal_sent = group_signal_sent or retry_sent
        group_signal_failed = group_signal_failed or retry_failed
        group_missing = group_missing or retry_missing
        _kill_parent_if_verified(process, leader_identity)
        try:
            process.wait(timeout=max(0.01, float(wait_timeout)))
        except subprocess.TimeoutExpired:
            pass
    # Keep the originally captured PGID for bounded liveness reconciliation
    # even when the leader disappeared before the ownership check.  This value
    # is used only for observation here; no signal is sent without a fresh
    # leader identity match.
    return _GroupTerminationResult(
        process_group_id=group_id or (leader_identity.process_group_id if leader_identity else None),
        ownership_verified=ownership_verified,
        group_signal_sent=group_signal_sent,
        group_signal_failed=group_signal_failed,
        group_missing=group_missing,
        parent_reaped=process.poll() is not None,
        descendant_identities=descendant_identities,
        sandbox_members_remaining=_seatbelt_members_remaining(process),
    )


def _remaining_process_group_members(
    process_group_id: int | None,
    *,
    wait_timeout: float = _PROCESS_STOP_WAIT_SECONDS,
) -> int | None:
    """Return the number of same-group processes still alive within a bound."""
    if process_group_id is None or process_group_id <= 0:
        return 0

    deadline = time.monotonic() + max(0.01, float(wait_timeout))
    if sys.platform == "darwin":
        while True:
            entries = _darwin_process_entries()
            if entries is None:
                return None
            member_count = sum(1 for entry in entries.values()
                               if entry.process_group_id == process_group_id and entry.state != "Z")
            if member_count == 0 or time.monotonic() >= deadline:
                return member_count
            time.sleep(0.01)
    proc_root = Path("/proc")
    while True:
        member_count: int | None = None
        if proc_root.is_dir():
            member_count = 0
            try:
                entries = tuple(proc_root.iterdir())
            except OSError:
                member_count = None
            else:
                for entry in entries:
                    if not entry.name.isdecimal():
                        continue
                    try:
                        stat_text = (entry / "stat").read_text(encoding="utf-8")
                        closing_paren = stat_text.rfind(")")
                        if closing_paren < 0:
                            continue
                        fields = stat_text[closing_paren + 2 :].split()
                        # After the comm field, state is field 0, ppid field 1,
                        # and process-group ID field 2.
                        if len(fields) >= 3 and fields[0] != "Z" and int(fields[2]) == process_group_id:
                            member_count += 1
                    except (OSError, ValueError):
                        try:
                            os.kill(int(entry.name), 0)
                        except ProcessLookupError:
                            continue
                        except PermissionError:
                            member_count = None
                            break
                        except OSError:
                            continue
                        member_count = None
                        break

        if member_count == 0:
            return 0
        if member_count is None:
            try:
                os.killpg(process_group_id, 0)
            except (AttributeError, ProcessLookupError):
                return 0
            except PermissionError:
                return None
            except OSError:
                return 0
            member_count = 1
        if time.monotonic() >= deadline:
            return member_count
        time.sleep(0.01)


def _remaining_process_descendants(
    descendant_identities: tuple[_ProcessDescendantIdentity, ...] | None,
    *,
    wait_timeout: float = _PROCESS_STOP_WAIT_SECONDS,
) -> int | None:
    """Count captured descendants that still have the same PID/start time."""
    if descendant_identities is None:
        return None
    deadline = time.monotonic() + max(0.01, float(wait_timeout))
    while True:
        remaining = 0
        for identity in descendant_identities:
            current = _read_process_identity(identity.pid)
            if current is None:
                try:
                    os.kill(identity.pid, 0)
                except ProcessLookupError:
                    continue
                except PermissionError:
                    return None
                except OSError:
                    continue
                return None
            if current.start_time == identity.start_time:
                remaining += 1
        if remaining == 0:
            return 0
        if time.monotonic() >= deadline:
            return remaining
        time.sleep(0.01)


def _termination_cleanup_status(
    termination: _GroupTerminationResult,
) -> tuple[str, int | None]:
    """Translate verified group/tree termination into status and survivor count."""
    if not termination.ownership_verified:
        # The leader may have exited between the pre-stop snapshot and the
        # ownership check.  A no-signal path can still complete safely when
        # the captured descendant identities and the original group both
        # prove empty.  Keep the result unknown while either observation is
        # unavailable or a captured identity remains live.
        group_remaining = _remaining_process_group_members(termination.process_group_id)
        descendant_remaining = _remaining_process_descendants(termination.descendant_identities)
        members_remaining = termination.sandbox_members_remaining
        if group_remaining is None or descendant_remaining is None or members_remaining is None:
            return "unknown", None
        remaining = max(group_remaining, descendant_remaining, members_remaining)
        if termination.parent_reaped and remaining == 0:
            return "stopped", 0
        return "unknown", remaining
    if termination.group_signal_failed:
        return "failed", _remaining_process_group_members(termination.process_group_id)
    if not (termination.group_signal_sent or termination.group_missing):
        return "failed", None
    group_remaining = _remaining_process_group_members(termination.process_group_id)
    descendant_remaining = _remaining_process_descendants(termination.descendant_identities)
    members_remaining = termination.sandbox_members_remaining
    if group_remaining is None or descendant_remaining is None or members_remaining is None:
        return "unknown", None
    remaining = max(group_remaining, descendant_remaining, members_remaining)
    if termination.parent_reaped and remaining == 0:
        return "stopped", 0
    if termination.parent_reaped and termination.group_signal_sent:
        return "unknown", remaining
    return "failed", remaining


class _BoundedPipeCapture:
    """Drain one child pipe while retaining only a bounded prefix.

    The drain reads the pipe's raw descriptor with ``os.read`` after a
    selector reports it readable, and it also watches a private wake pipe.
    ``finish`` stops a drain that has not reached EOF by writing to the wake
    pipe; it never closes the child pipe itself. Closing the ``Popen``
    ``BufferedReader`` from another thread would take the buffer lock that a
    blocked ``read`` holds, and closing a raw descriptor does not interrupt a
    ``read`` already blocked on it on Linux, so either would wait for a
    descendant that still holds the write end (#1234).

    ``stream`` must be a binary OS pipe (a ``text=False`` ``Popen`` pipe)
    that the capture owns from construction: the drain thread is its only
    reader, and only the drain closes it and the wake pipe, when it ends.
    """

    def __init__(self, stream: Any, *, limit: int = _PROCESS_OUTPUT_BYTES) -> None:
        self._stream = stream
        self._limit = max(1, int(limit))
        self._buffer = bytearray()
        self.truncated = False
        self._done = threading.Event()
        # Guards the wake pipe's lifetime: ``finish`` writes to it only while
        # the drain has not closed it, so a recycled descriptor is never hit.
        self._wake_lock = threading.Lock()
        self._wake_closed = True
        self._thread: threading.Thread | None = None
        if stream is None:
            self._done.set()
            return
        try:
            self._fd = stream.fileno()
        except (OSError, ValueError):
            # Already closed: nothing to drain, as when a read hits the close.
            self._close_stream()
            self._done.set()
            return
        # Set up every descriptor here, so exhaustion surfaces to the caller
        # instead of silently discarding the child's output in the drain.
        selector = selectors.DefaultSelector()
        wake: tuple[int, int] | None = None
        try:
            wake = os.pipe()
            os.set_blocking(wake[1], False)
            selector.register(self._fd, selectors.EVENT_READ)
            selector.register(wake[0], selectors.EVENT_READ)
        except BaseException:
            self._release_setup(selector, wake)
            raise
        self._selector = selector
        self._wake_read, self._wake_write = wake
        self._wake_closed = False
        thread = threading.Thread(target=self._drain, daemon=True)
        try:
            thread.start()
        except RuntimeError:
            # The thread never ran, so no drain owns these descriptors.
            self._wake_closed = True
            self._release_setup(selector, wake)
            raise
        self._thread = thread

    @staticmethod
    def _release_setup(selector: selectors.BaseSelector, wake: tuple[int, int] | None) -> None:
        selector.close()
        if wake is not None:
            os.close(wake[0])
            os.close(wake[1])

    def _append(self, chunk: bytes) -> None:
        remaining = self._limit - len(self._buffer)
        if remaining > 0:
            self._buffer.extend(chunk[:remaining])
        if len(chunk) > max(0, remaining):
            self.truncated = True

    def _close_stream(self) -> None:
        try:
            self._stream.close()
        except (OSError, ValueError):
            pass

    def _drain(self) -> None:
        try:
            while True:
                ready = {key.fd for key, _ in self._selector.select()}
                # The selector reported the pipe readable, so a read returns
                # at once: data, or EOF once every writer is gone.
                if self._fd in ready:
                    chunk = os.read(self._fd, _PROCESS_PIPE_CHUNK_BYTES)
                    if not chunk:
                        return
                    self._append(chunk)
                if self._wake_read in ready:
                    # ``finish`` stopped a drain that a descendant-held pipe
                    # kept from reaching EOF. Output that was ready alongside
                    # the stop was read above (one chunk, so a writer that
                    # never pauses cannot hold the stop); keep the prefix.
                    return
        except (OSError, ValueError):
            return
        finally:
            self._selector.close()
            # The drain owns the pipe: release it once it is read to EOF or
            # stopped, so no file object outlives the capture. No other
            # thread reads it, so this close takes no contended lock.
            self._close_stream()
            with self._wake_lock:
                self._wake_closed = True
                os.close(self._wake_read)
                os.close(self._wake_write)
            self._done.set()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def _stop(self) -> None:
        with self._wake_lock:
            if self._wake_closed:
                return
            try:
                os.write(self._wake_write, b"\0")
            except BlockingIOError:
                # The wake pipe already holds an unread stop byte.
                pass

    def finish(self, *, timeout: float = 1.0) -> None:
        if self._thread is None:
            return
        self._thread.join(timeout=max(0.0, timeout))
        if self._thread.is_alive():
            self._stop()
            self._thread.join(timeout=0.05)

    def text(self) -> str:
        return bytes(self._buffer).decode("utf-8", errors="replace")


def _bounded_reap_process(
    process: subprocess.Popen[Any],
    *,
    captures: tuple[_BoundedPipeCapture, _BoundedPipeCapture] | None = None,
    timeout: float = 1.0,
) -> tuple[str, str]:
    """Reap bounded captures without reading an unbounded child pipe."""
    if captures is not None:
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
        deadline = time.monotonic() + max(0.0, timeout)
        for capture in captures:
            capture.finish(timeout=max(0.0, deadline - time.monotonic()))
        return captures[0].text(), captures[1].text()

    # Defensive callers that do not yet own capture threads still get the same
    # bounded behavior; never fall back to ``communicate`` here.
    fallback_captures = (
        _BoundedPipeCapture(process.stdout),
        _BoundedPipeCapture(process.stderr),
    )
    return _bounded_reap_process(process, captures=fallback_captures, timeout=timeout)


def _stop_after_capture_setup_failure(
    process: subprocess.Popen[Any],
    *,
    leader_identity: _ProcessLeaderIdentity | None,
    started_capture: _BoundedPipeCapture | None,
) -> tuple[str, int | None]:
    """Stop and reap a child whose pipe captures could not all be built (#1255).

    ``started_capture`` is the stdout capture when it was built before the
    stderr capture failed; its drain owns and closes stdout. Every other pipe
    has no drain, so it is closed here, before the kill: nothing reads it, so
    a write the child makes after the close only gets SIGPIPE, and a kill
    that raises cannot leave it open. The child is stopped through the same
    bounded group kill and bounded reap as a timeout or cancel.
    """
    for stream in (process.stdout, process.stderr):
        if stream is None:
            continue
        if started_capture is not None and stream is process.stdout:
            continue
        try:
            stream.close()
        except (OSError, ValueError):
            pass
    try:
        descendant_identities = _snapshot_process_descendants(process, leader_identity)
        termination = _kill_process_group(
            process,
            leader_identity=leader_identity,
            descendant_identities=descendant_identities,
        )
    finally:
        # Even when the kill raised, bound the started drain: ``finish`` stops
        # it if the pipe has not reached EOF, and the drain closes stdout. A
        # ``None`` stream capture is already done and starts no thread.
        _bounded_reap_process(
            process,
            captures=(
                started_capture if started_capture is not None else _BoundedPipeCapture(None),
                _BoundedPipeCapture(None),
            ),
        )
    return _termination_cleanup_status(termination)


@dataclass
class OwnedRunCleanup:
    """Cleanup outcome of one owned child, readable even when the run raised.

    ``run_owned_argv`` updates it before returning or re-raising, so a caller
    that owns per-run state (a worker root) can decide in its own ``finally``
    whether that state is safe to delete.
    """

    status: str = "not_requested"
    remaining_descendants: int | None = None


@dataclass(frozen=True)
class OwnedRunResult:
    exit_code: int | None
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    timed_out: bool
    cancelled: bool
    cleanup_status: str
    remaining_descendants: int | None


def run_owned_argv(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_seconds: float,
    cancel_event: threading.Event | None = None,
    stdout_limit: int = _PROCESS_OUTPUT_BYTES,
    stderr_limit: int = _PROCESS_OUTPUT_BYTES,
    stdin: int | None = None,
    cleanup: OwnedRunCleanup | None = None,
    sandbox: process_sandbox.SandboxLaunch | None = None,
    on_spawn: Callable[[subprocess.Popen[bytes], _ProcessLeaderIdentity | None], None] | None = None,
) -> OwnedRunResult:
    """Run one argv as an owned child: bounded capture, group kill and reap.

    This is the launch/wait/stop body of ``run_command`` (#1264 extracted it
    unchanged so a backend owner can reuse it). The child starts with
    ``shell=False`` in a new session; both pipes are drained with bounded
    captures; a timeout or ``cancel_event`` stops the verified process group
    and reaps it; a capture setup failure stops the child and re-raises
    (#1255). ``cleanup`` receives the cleanup status on every path.

    ``sandbox`` (#1103, ``run_command`` only) forks the child on the sandbox
    launcher thread with the view's fds, then waits for the in-sandbox guard's
    sentinel: a launch that never reached the target is stopped, reaped and
    raised as ``_SandboxStartupFailed``, never returned as a command result.
    ``on_spawn`` sees the leader as soon as it exists (the manager's launch
    fence registers it there).
    """
    state = cleanup if cleanup is not None else OwnedRunCleanup()
    process: subprocess.Popen[bytes] | None = None
    leader_identity: _ProcessLeaderIdentity | None = None
    captures: tuple[_BoundedPipeCapture, _BoundedPipeCapture] | None = None
    # Set once a path below has already stopped the child before raising.
    child_stopped = False
    popen_kwargs: dict[str, Any] = {}
    if stdin is not None:
        popen_kwargs["stdin"] = stdin
    try:
        if sandbox is None:
            process = subprocess.Popen(
                argv,
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=False,
                shell=False,
                env=env,
                start_new_session=True,
                **popen_kwargs,
            )
        else:
            process = _spawn_sandboxed(
                argv,
                network=sandbox.network,
                seatbelt_token=getattr(sandbox, "token", None),
                network_mode=getattr(sandbox, "network_mode", "joined"),
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=False,
                shell=False,
                env=env,
                start_new_session=True,
                pass_fds=sandbox.pass_fds,
                **popen_kwargs,
            )
            sandbox.close_child_fds()
        # start_new_session makes the child PID the process-group leader.
        # Retain its start time and PGID so a later timeout cannot signal a
        # recycled PID's process group.
        leader_identity = _capture_process_identity(process)
        if on_spawn is not None:
            on_spawn(process, leader_identity)
        stdout_capture: _BoundedPipeCapture | None = None
        try:
            stdout_capture = _BoundedPipeCapture(process.stdout, limit=stdout_limit)
            captures = (stdout_capture, _BoundedPipeCapture(process.stderr, limit=stderr_limit))
        except BaseException:
            # The child is running but not every pipe has a drain (#1255).
            # Stop it on the timeout/cancel path, then re-raise. The status
            # starts as failed so an interrupted cleanup keeps the caller's
            # state; a completed cleanup overwrites it.
            state.status = "failed"
            try:
                state.status, state.remaining_descendants = _stop_after_capture_setup_failure(
                    process,
                    leader_identity=leader_identity,
                    started_capture=stdout_capture,
                )
            except Exception:
                # Keep the caller's state and surface the setup failure.
                logger.warning("Failed to stop a command after pipe capture setup failed", exc_info=True)
            if state.status not in {"not_requested", "stopped"}:
                logger.warning(
                    "Pipe capture setup failed; command cleanup is %s, retaining caller state",
                    state.status,
                )
            child_stopped = True
            raise
        deadline = time.monotonic() + timeout_seconds
        if sandbox is not None:
            # No startup deadline: the launch ends on the guard's report or
            # EOF; only the command's own deadline and cancellation interrupt
            # the wait, and the loop below then stops the group as usual.
            startup = process_sandbox.await_startup(
                process,
                sandbox.status_read_fd,
                interrupted=lambda: time.monotonic() >= deadline
                or (cancel_event is not None and cancel_event.is_set()),
            )
            if startup not in (None, process_sandbox.STARTUP_INTERRUPTED):
                termination = _kill_process_group(
                    process,
                    leader_identity=leader_identity,
                    descendant_identities=_snapshot_process_descendants(process, leader_identity),
                )
                state.status, state.remaining_descendants = _termination_cleanup_status(termination)
                _stdout, diagnostic = _bounded_reap_process(process, captures=captures)
                child_stopped = True
                raise _SandboxStartupFailed(startup, diagnostic)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout_seconds)
            if process.poll() is not None and captures[0].done and captures[1].done:
                break
            if cancel_event is not None and cancel_event.is_set():
                descendant_identities = _snapshot_process_descendants(
                    process,
                    leader_identity,
                )
                termination = _kill_process_group(
                    process,
                    leader_identity=leader_identity,
                    descendant_identities=descendant_identities,
                )
                state.status, state.remaining_descendants = _termination_cleanup_status(termination)
                stdout, stderr = _bounded_reap_process(process, captures=captures)
                return OwnedRunResult(
                    exit_code=process.returncode,
                    stdout=stdout,
                    stderr=stderr,
                    stdout_truncated=captures[0].truncated,
                    stderr_truncated=captures[1].truncated,
                    timed_out=False,
                    cancelled=True,
                    cleanup_status=state.status,
                    remaining_descendants=state.remaining_descendants,
                )
            time.sleep(min(0.05, remaining))
    except subprocess.TimeoutExpired as exc:
        if process is not None:
            descendant_identities = _snapshot_process_descendants(
                process,
                leader_identity,
            )
            termination = _kill_process_group(
                process,
                leader_identity=leader_identity,
                descendant_identities=descendant_identities,
            )
            state.status, state.remaining_descendants = _termination_cleanup_status(termination)
            if captures is not None:
                stdout, stderr = _bounded_reap_process(process, captures=captures)
            else:
                stdout, stderr = _bounded_reap_process(process)
        else:
            stdout, stderr = exc.stdout or "", exc.stderr or ""
        return OwnedRunResult(
            exit_code=process.returncode if process is not None else None,
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=bool(captures is not None and captures[0].truncated),
            stderr_truncated=bool(captures is not None and captures[1].truncated),
            timed_out=True,
            cancelled=False,
            cleanup_status=state.status,
            remaining_descendants=state.remaining_descendants,
        )
    except BaseException:
        # Any other exception after the fork (identity capture, ``on_spawn``,
        # the startup wait, the wait loop itself) stops and reaps the child
        # before it propagates (#1399 re-review S2): a run never leaves an
        # unowned command behind.
        if process is not None and not child_stopped:
            state.status = "failed"
            try:
                stopped = _stop_unregistered_child(process, leader_identity)
                if captures is not None:
                    _bounded_reap_process(process, captures=captures)
                else:
                    for stream in (process.stdout, process.stderr):
                        if stream is not None:
                            stream.close()
                state.status = "stopped" if stopped else "unknown"
            except Exception:
                logger.warning("Failed to stop a command after an error past its fork", exc_info=True)
        raise

    return OwnedRunResult(
        exit_code=process.returncode,
        stdout=captures[0].text(),
        stderr=captures[1].text(),
        stdout_truncated=captures[0].truncated,
        stderr_truncated=captures[1].truncated,
        timed_out=False,
        cancelled=False,
        cleanup_status=state.status,
        remaining_descendants=state.remaining_descendants,
    )


def _command_env(*, worker_root: Path | None = None, path: str | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key in _ENV_ALLOWLIST
    }
    # Resolve allowlisted helper commands (for example ``pytest``) from the
    # same interpreter environment that owns this runtime.  A caller's PATH
    # can put a user-level wrapper ahead of the active virtualenv; that wrapper
    # may point at a different Python installation and make an otherwise valid
    # deterministic workflow fail before it reaches its governed handler.
    # Preserve the virtualenv wrapper directory. ``sys.executable`` commonly
    # points through a symlink into a shared interpreter installation, while
    # sibling entry points such as ``pytest`` live beside the wrapper itself.
    interpreter_bin = str(Path(sys.executable).absolute().parent)
    caller_path = env.get("PATH", "") if path is None else path
    env["PATH"] = os.pathsep.join(
        entry for entry in (interpreter_bin, caller_path) if entry
    )
    env.setdefault("PYTHONUNBUFFERED", "1")
    env["SERAPH_SANDBOX_ENV"] = "allowlisted"
    if worker_root is None:
        env["HOME"] = str(_workspace_root())
        return env
    worker_root_str = str(worker_root)
    env["HOME"] = worker_root_str
    env["TMPDIR"] = worker_root_str
    env["TMP"] = worker_root_str
    env["TEMP"] = worker_root_str
    env["XDG_CACHE_HOME"] = worker_root_str
    env["XDG_STATE_HOME"] = worker_root_str
    env["XDG_DATA_HOME"] = worker_root_str
    env["PIP_CACHE_DIR"] = worker_root_str
    env["NPM_CONFIG_CACHE"] = worker_root_str
    return env


def _normalize_command_invocation(
    *,
    command: str,
    args_json: str = "",
    cwd: str = "",
) -> tuple[str, list[str], Path]:
    executable = _normalize_command(command)
    args = _parse_args_json(args_json)
    resolved_cwd = _normalize_cwd(cwd)
    _validate_interpreter_args(executable, args)
    _validate_workspace_scoped_args(executable, args, resolved_cwd)
    return executable, _sed_sandboxed_args(executable, args), resolved_cwd


@dataclass
class ManagedProcess:
    process_id: str
    popen: subprocess.Popen[str]
    command: str
    args: list[str]
    cwd: str
    output_path: Path
    worker_root: Path
    started_at: datetime
    owner_session_id: str | None
    process_group_id: int | None
    leader_identity: _ProcessLeaderIdentity | None
    stop_claimed: bool = False
    stop_requested: bool = False
    cleanup_status: str | None = None
    # Persist the last complete pre-stop process-tree snapshot.  If the
    # leader exits before a later stop/reconciliation call, this lets cleanup
    # check the original descendants by PID and start time without signaling
    # an unverified, potentially recycled process group.
    descendant_identities: tuple[_ProcessDescendantIdentity, ...] | None = None
    # #1130 slice 2: "pasta" when its agent network has internet, else "none".
    network_egress: str = "none"
    # #1129/#1684: optional host-side 127.0.0.1 <-> Unix-socket forwarder on macOS.
    loopback_forwarder: macos_socket_forwarder.SyncMacOsLoopbackSocketForwarder | None = field(
        default=None,
        repr=False,
    )

    def status_payload(self) -> dict[str, Any]:
        exit_code = self.popen.poll()
        payload: dict[str, Any] = {
            "process_id": self.process_id,
            "pid": self.popen.pid,
            "command": self.command,
            "args": list(self.args),
            "cwd": self.cwd,
            "status": "running" if exit_code is None else "exited",
            "exit_code": exit_code,
            "started_at": self.started_at.isoformat(),
            "output_path": str(self.output_path),
            "worker_root": str(self.worker_root),
            "worker_disposable": True,
            "trust_partition": "session_disposable_worker",
            "session_scoped": self.owner_session_id is not None,
            "session_id": self.owner_session_id,
            # #1130: the process runs in its session's private agent network,
            # with internet through pasta or without (slice 2).
            "network": ("session" if self.owner_session_id is not None else "unscoped")
            + ("_internet" if self.network_egress == "pasta" else "_private"),
            "leader_identity_verified": self.leader_identity is not None,
            "stop_requested": self.stop_requested,
            "cleanup_status": self.cleanup_status,
        }
        if self.loopback_forwarder is not None and self.loopback_forwarder.endpoint is not None:
            payload["forwarded_loopback"] = self.loopback_forwarder.endpoint.as_payload()
        return payload


class SessionProcessCleanupError(RuntimeError):
    """Raised when session teardown cannot prove all owned processes stopped."""

    def __init__(self, receipt: dict[str, Any]):
        self.receipt = dict(receipt)
        super().__init__(
            "session process cleanup did not complete: "
            f"unknown={self.receipt.get('unknown', 0)}, "
            f"failed={self.receipt.get('failed', 0)}, "
            f"conflict={self.receipt.get('conflict', 0)}"
        )


class SessionCleanupInProgressError(RuntimeError):
    """Raised when a direct process stop races session teardown."""


@dataclass
class _LaunchTicket:
    """One launch inside the manager's launch fence (#1103).

    Open from admission to the fence until the leader is registered; a fence
    (workspace swap, shutdown) waits only for open tickets, a window that
    holds no blocking wait. ``fenced`` records that a fence stopped this
    launch before it reported, so the caller says so instead of a startup failure;
    ``session_stopped`` records the same for the owning session's teardown,
    from the moment the ticket is issued: a launch marked before its fork
    never forks, and one marked between its last check and its registration
    stops its own child. ``manager_stopping`` says the fence or teardown took
    the forked leader and is stopping it (the launch waits on ``stop_done``).
    """

    owner_session_id: str | None = None
    open: bool = True
    fenced: bool = False
    session_stopped: bool = False
    manager_stopping: bool = False
    # Set (under the manager lock) right before the fork: a ticket marked
    # while still unforked can never fork; one marked while forking stops its
    # own child and reports the outcome through ``stop_done``.
    forking: bool = False
    # The cleanup status of that manager stop; ``stop_done`` is set once it ran.
    stop_status: str | None = None
    stop_done: threading.Event = field(default_factory=threading.Event, repr=False)
    process: subprocess.Popen[Any] | None = None
    identity: _ProcessLeaderIdentity | None = field(default=None, repr=False)


def _stop_inflight_launch(ticket: _LaunchTicket) -> str:
    """Stop one in-flight launch through its verified group; its cleanup status.

    The status is recorded on the ticket and ``stop_done`` is set however the
    stop ends, so the launching call (waiting on it) never waits forever.
    """
    popen, identity = ticket.process, ticket.identity
    status = "failed"
    try:
        termination = _kill_process_group(
            popen,
            leader_identity=identity,
            descendant_identities=_snapshot_process_descendants(popen, identity),
        )
        status, _remaining = _termination_cleanup_status(termination)
    except Exception:
        logger.exception("In-flight command stop failed for pid %s", getattr(popen, "pid", None))
    finally:
        ticket.stop_status = status
        ticket.stop_done.set()
    return status


class ProcessRuntimeManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._processes: dict[str, ManagedProcess] = {}
        # In-flight sandboxed commands not (yet) in ``_processes``: every
        # run_command, and a start_process until its guard reported (#1103).
        self._inflight: dict[int, _LaunchTicket] = {}
        # Launch fence (#1103): workspace swaps and shutdown refuse new
        # launches and wait until every launch that already passed the fence
        # has registered its leader, so a stop-all cannot miss a process
        # forked meanwhile.
        self._launch_idle = threading.Condition(self._lock)
        self._launches_blocked = 0
        self._launching = 0
        # Open tickets (issued, not yet registered), so a session teardown
        # also reaches a launch of that session that has not forked yet.
        self._open_tickets: dict[int, _LaunchTicket] = {}
        self._stopping_sessions: set[str] = set()
        self._last_session_cleanup_receipt: dict[str, Any] | None = None
        # Agent networks (#1130, ADR-039), keyed by session id (None: launches
        # with no session). Created and stopped only on the launcher thread,
        # so a network's fds stay valid from its lookup to the fork.
        self._networks: dict[str | None, process_sandbox.AgentNetwork] = {}

    @property
    def last_session_cleanup_receipt(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._last_session_cleanup_receipt) if self._last_session_cleanup_receipt else None

    @staticmethod
    def _sorted_process_payloads(processes: list[ManagedProcess]) -> list[dict[str, Any]]:
        return [
            process.status_payload()
            for process in sorted(
                processes,
                key=lambda item: item.started_at,
                reverse=True,
            )
        ]

    @staticmethod
    def _is_visible_to_session(process: ManagedProcess, session_id: str | None) -> bool:
        if process.owner_session_id is None:
            return session_id is None
        return process.owner_session_id == session_id

    @staticmethod
    def _stop_managed_process(process: ManagedProcess, *, force: bool) -> dict[str, Any]:
        # Close any host-side loopback forwarder immediately on stop entry so
        # no further traffic enters the sandbox while the child is stopping.
        if process.loopback_forwarder is not None:
            try:
                process.loopback_forwarder.close()
            except Exception:
                logger.debug("Failed to close macOS loopback forwarder on stop entry for %s", process.process_id, exc_info=True)
        process_group_id = process.process_group_id
        current_descendant_identities = _snapshot_process_descendants(
            process.popen,
            process.leader_identity,
        )
        if current_descendant_identities is not None:
            process.descendant_identities = current_descendant_identities
        descendant_identities = (
            current_descendant_identities
            if current_descendant_identities is not None
            else process.descendant_identities
        )
        group_signal_sent = False
        group_signal_failed = False
        ownership_verified = False
        group_missing = False
        if force:
            termination = _kill_process_group(
                process.popen,
                leader_identity=process.leader_identity,
                descendant_identities=descendant_identities,
            )
        else:
            (
                term_group_id,
                term_verified,
                term_sent,
                term_failed,
                term_missing,
            ) = _signal_verified_process_group(
                process.popen,
                leader_identity=process.leader_identity,
                signal_number=signal.SIGTERM,
            )
            process_group_id = process_group_id or term_group_id
            ownership_verified = term_verified
            group_signal_sent = term_sent
            group_signal_failed = term_failed
            group_missing = term_missing
            if term_failed:
                # Direct parent termination is allowed only after the same
                # leader-identity check used for group signaling.
                _kill_parent_if_verified(process.popen, process.leader_identity)
            try:
                process.popen.wait(timeout=_PROCESS_STOP_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                termination = _kill_process_group(
                    process.popen,
                    leader_identity=process.leader_identity,
                    descendant_identities=descendant_identities,
                )
                process_group_id = process_group_id or termination.process_group_id
                ownership_verified = ownership_verified or termination.ownership_verified
                group_signal_sent = group_signal_sent or termination.group_signal_sent
                group_signal_failed = group_signal_failed or termination.group_signal_failed
                group_missing = group_missing or termination.group_missing
                termination = _GroupTerminationResult(
                    process_group_id=process_group_id,
                    ownership_verified=ownership_verified,
                    group_signal_sent=group_signal_sent,
                    group_signal_failed=group_signal_failed,
                    group_missing=group_missing,
                    parent_reaped=termination.parent_reaped,
                    descendant_identities=descendant_identities,
                    sandbox_members_remaining=termination.sandbox_members_remaining,
                )
            else:
                termination = _GroupTerminationResult(
                    process_group_id=process_group_id,
                    ownership_verified=ownership_verified,
                    group_signal_sent=group_signal_sent,
                    group_signal_failed=group_signal_failed,
                    group_missing=group_missing,
                    parent_reaped=process.popen.poll() is not None,
                    descendant_identities=descendant_identities,
                    sandbox_members_remaining=_seatbelt_members_remaining(process.popen),
                )

        cleanup_status, remaining_descendants = _termination_cleanup_status(termination)
        process.cleanup_status = cleanup_status
        payload = process.status_payload()
        payload.update(
            {
                "stop_requested": True,
                "stopped": cleanup_status == "stopped",
                "cleanup_status": cleanup_status,
                "remaining_descendants": remaining_descendants,
            }
        )
        return payload

    @staticmethod
    def _delete_process_artifacts(process: ManagedProcess) -> bool:
        removed = True
        if process.loopback_forwarder is not None:
            try:
                process.loopback_forwarder.close()
            except Exception:
                removed = False
                logger.debug("Failed to close macOS loopback forwarder for %s", process.process_id, exc_info=True)
        token = getattr(process.popen, "_seraph_seatbelt_token", None)
        if token is not None:
            # #1129: the launch token goes with its stopped processes.
            try:
                token.remove()
            except OSError:
                removed = False
        try:
            process.output_path.unlink(missing_ok=True)
        except OSError:
            removed = False
            logger.debug("Failed to delete process log %s", process.output_path, exc_info=True)
        return _delete_runtime_dir(process.worker_root) and removed

    @staticmethod
    def _cleanup_worker_if_exited(process: ManagedProcess) -> None:
        # Keep the worker root while its handle remains registered.  A leader
        # can exit before stop recovery runs, and deleting the root here would
        # make an identity-unknown handle less recoverable.
        if process.popen.poll() is None:
            descendant_identities = _snapshot_process_descendants(
                process.popen,
                process.leader_identity,
            )
            if descendant_identities is not None:
                process.descendant_identities = descendant_identities

    def launches_refused(self) -> bool:
        with self._lock:
            return bool(self._launches_blocked)

    def _enter_launch(self, owner_session_id: str | None = None) -> _LaunchTicket:
        with self._lock:
            if self._launches_blocked:
                raise ValueError("workspace maintenance is in progress; agent commands are temporarily unavailable.")
            if owner_session_id is not None and owner_session_id in self._stopping_sessions:
                raise ValueError("session cleanup is in progress; start_process is temporarily unavailable.")
            self._launching += 1
            ticket = _LaunchTicket(owner_session_id=owner_session_id)
            self._open_tickets[id(ticket)] = ticket
            return ticket

    def _close_ticket_locked(self, ticket: _LaunchTicket) -> None:
        if ticket.open:
            ticket.open = False
            self._launching -= 1
            self._open_tickets.pop(id(ticket), None)
            self._launch_idle.notify_all()

    def _claim_fork(self, ticket: _LaunchTicket) -> None:
        """Refuse a launch whose session teardown already began, else mark it forking (one step)."""
        with self._lock:
            if ticket.session_stopped:
                raise ValueError(_SESSION_STOPPED_MESSAGE)
            ticket.forking = True

    def _spawned(self, ticket: _LaunchTicket, process: subprocess.Popen[Any],
                 identity: _ProcessLeaderIdentity | None) -> bool:
        """Register a just-forked leader and leave the launch window.

        False when the session's teardown marked the launch after its last
        check and before this registration: the teardown never saw the
        leader, so the caller stops it. The ticket then stays open until
        that stop ends (``_finish_launch``), so a workspace fence still
        waits for it, and the teardown waits on ``stop_done`` for its outcome.
        """
        with self._lock:
            ticket.process, ticket.identity = process, identity
            if ticket.session_stopped:
                return False
            self._close_ticket_locked(ticket)
            self._inflight[process.pid] = ticket
            return True

    def _finish_launch(self, ticket: _LaunchTicket) -> None:
        if ticket.session_stopped and not ticket.manager_stopping and not ticket.stop_done.is_set():
            # A marked launch that ended without a self-stop never forked.
            ticket.stop_status = ticket.stop_status or ("stopped" if ticket.process is None else "failed")
            ticket.stop_done.set()
        with self._lock:
            self._close_ticket_locked(ticket)
            if ticket.process is not None and self._inflight.get(ticket.process.pid) is ticket:
                del self._inflight[ticket.process.pid]

    @contextmanager
    def launches_blocked(self):
        """Refuse new launches and wait for in-flight launch windows to register.

        The window between the fence and the leader's registration builds the
        view and forks; it never waits on the child, so this wait ends
        without a deadline. Reentrant; launches resume when the outermost
        block exits.
        """
        with self._lock:
            self._launches_blocked += 1
            while self._launching:
                self._launch_idle.wait()
        try:
            yield
        finally:
            with self._lock:
                self._launches_blocked -= 1

    def stop_all_processes(self) -> dict[str, int]:
        """Force-stop and reap every process-tool child (shutdown, workspace swap; #1103).

        Call under ``launches_blocked``. Background processes are stopped like
        a session teardown; in-flight commands are killed through their
        verified group (their callers then report the stop). The receipt
        counts what could not be proven stopped.
        """
        with self._lock:
            claimed = [process for process in self._processes.values() if not process.stop_claimed]
            conflicts = len(self._processes) - len(claimed)
            for process in claimed:
                process.stop_claimed = True
                process.stop_requested = True
            inflight = list(self._inflight.values())
            for ticket in inflight:
                ticket.fenced = True
                ticket.manager_stopping = True
        stopped = unknown = failed = 0
        for ticket in inflight:
            status = _stop_inflight_launch(ticket)
            stopped += status == "stopped"
            unknown += status == "unknown"
            failed += status not in {"stopped", "unknown"}
        for process in claimed:
            try:
                status = self._stop_managed_process(process, force=True)["cleanup_status"]
                if status == "stopped" and not self._delete_process_artifacts(process):
                    status = "failed"
            except Exception:
                logger.exception("Managed process stop failed for %s", process.process_id)
                status = "failed"
            with self._lock:
                process.stop_claimed = False
                if status == "stopped":
                    self._processes.pop(process.process_id, None)
            stopped += status == "stopped"
            unknown += status == "unknown"
            failed += status not in {"stopped", "unknown"}
        # #1130: then every agent network (anchors stopped by identity).
        networks = self._stop_agent_networks()
        network_unknown = sum(status != "stopped" for status in networks.values())
        if sys.platform == "darwin":
            # #1129: token files (and processes) a crashed backend left behind.
            process_seatbelt.sweep_stale_tokens()
        return {"requested": len(claimed) + len(inflight) + conflicts, "stopped": stopped,
                "unknown": unknown + network_unknown, "failed": failed, "conflict": conflicts,
                "agent_networks": len(networks), "agent_networks_unknown": network_unknown}

    # ------------------------------------------------- agent networks (#1130)

    def _agent_network(
        self, key: str | None, posture: process_sandbox.ProcessIsolationPosture
    ) -> process_sandbox.AgentNetwork:
        """The agent network of ``key``, created on its first launch (launcher thread only).

        Called under the launch's ticket, so a workspace fence waits for it and
        no network is created while launches are blocked. A session whose
        teardown began gets none. A network whose anchor died is rebuilt when
        nothing still runs in it; otherwise the launch is refused with
        ``agent_network_lost`` and nothing is stopped automatically.
        """
        with self._lock:
            if key is not None and key in self._stopping_sessions:
                raise ValueError("session cleanup is in progress; agent commands are temporarily unavailable.")
            network = self._networks.get(key)
        stale = network is not None and network.egress != posture.egress
        if network is not None and (stale or not network.alive()):
            if network.has_live_members():
                # A network built for another internet setting (the posture
                # changed under it) is never reused, and never stopped here.
                raise process_sandbox.blocked("agent_network_changed" if stale and network.alive()
                                              else "agent_network_lost")
            status = network.stop()
            with self._lock:
                if self._networks.get(key) is network:
                    del self._networks[key]
            if status != "stopped":
                raise process_sandbox.blocked("agent_network_failed", "the previous network could not be released")
            network = None
        interrupted = self._network_setup_interrupted(key)
        try:
            # #1130 Q6: this host's own addresses, re-read at each launch;
            # their /32 routes change only when the list really changed.
            host_blocks = process_sandbox.host_addresses() if posture.egress == "pasta" else ()
        except OSError as exc:
            raise process_sandbox.blocked("agent_network_failed", f"host addresses unreadable ({type(exc).__name__})"
                                          ) from None
        if network is not None:
            try:
                network.refresh_host_blocks(host_blocks, interrupted=interrupted)
                # #1130 slice 3: a network built with another operator allow-list
                # (a change the Settings write could not apply, or a restore)
                # gets pasta restarted with this posture's before the launch.
                if network.egress == "pasta" and network.allowlist != posture.allowlist:
                    network.restart_pasta(posture, interrupted=interrupted)
            except process_sandbox.AgentNetworkFailed as exc:
                raise process_sandbox.blocked("agent_network_failed", exc.diagnostic) from None
            except OSError as exc:
                raise process_sandbox.blocked("agent_network_failed", type(exc).__name__) from None
            return network
        runtime, _executables = _sandbox_runtime()
        try:
            network = process_sandbox.AgentNetwork.create(
                posture, runtime, scope="session" if key is not None else "unscoped", host_blocks=host_blocks,
                interrupted=interrupted,
            )
        except process_sandbox.AgentNetworkInterrupted as exc:
            raise process_sandbox.blocked("agent_network_failed", exc.diagnostic) from None
        except process_sandbox.AgentNetworkFailed as exc:
            # The host may have changed under the cached probe (pasta removed
            # or refused): the next probe decides again, and an internet
            # failure there gives a typed no-internet posture.
            process_sandbox.clear_probe_cache()
            raise process_sandbox.blocked("agent_network_failed", exc.diagnostic) from None
        with self._lock:
            self._networks[key] = network
        return network

    def apply_agent_network_allowlist(self) -> dict[str, int]:
        """Bring every live agent network to the operator allow-list now in effect (#1130 slice 3).

        Called by the Settings write after a real change of the allow-list (an
        event, no watcher, no clock). It runs wholly on the launcher thread,
        where networks are created and launches fork, and reads the posture
        (so the saved allow-list) there: applies run in the order they were
        asked for and each applies the list saved when it runs, so an older
        list can never be applied after a newer one. Each network with
        internet whose pasta was built with another list gets pasta restarted:
        a removed entry stops working at once, for open connections too.

        Fail closed: a network whose restart fails for any reason, and every
        internet network when the posture cannot be read, loses pasta and is
        marked broken (``drop_egress``), so no network keeps an older, wider
        allow-list; launches then rebuild it or refuse with
        ``agent_network_lost``. During a workspace fence nothing is touched:
        the fence stops every network.
        """
        def apply() -> dict[str, int]:
            result = {"restarted": 0, "failed": 0}
            with self._lock:
                if self._launches_blocked:
                    return result
                networks = list(self._networks.items())
            try:
                posture = _sandbox_posture()
            except Exception:
                logger.warning("The sandbox posture could not be read to apply the allow-list; agent networks "
                               "lose internet until rebuilt", exc_info=True)
                posture = None
            for key, network in networks:
                if network.egress != "pasta" or not network.alive():
                    continue
                if posture is not None and network.allowlist == posture.allowlist:
                    continue
                try:
                    if posture is None or not posture.isolated or posture.egress != "pasta":
                        raise process_sandbox.AgentNetworkFailed("no internet posture to apply the allow-list to")
                    network.restart_pasta(posture, interrupted=self._network_setup_interrupted(key))
                    result["restarted"] += 1
                except Exception:
                    logger.warning("An agent network could not apply the new allow-list; it loses internet and "
                                   "is not used again", exc_info=True)
                    try:
                        network.drop_egress()
                    except Exception:
                        logger.exception("Dropping an agent network's internet failed")
                    result["failed"] += 1
            return result

        return _launcher.run(apply)

    def _network_setup_interrupted(self, key: str | None) -> Callable[[], bool]:
        """Whether a network setup still waiting should stop: a fence began, or ``key``'s teardown did."""
        def interrupted() -> bool:
            with self._lock:
                return bool(self._launches_blocked) or (key is not None and key in self._stopping_sessions)

        return interrupted

    def _network_for(
        self, key: str | None, posture: process_sandbox.ProcessIsolationPosture
    ) -> Callable[[], process_sandbox.AgentNetwork]:
        if posture.seatbelt:
            # #1129: macOS commands have no network to resolve.
            return lambda: None
        return lambda: self._agent_network(key, posture)

    def _release_idle_network(self, key: str | None) -> str:
        """Release ``key``'s network once nothing uses it; ``kept``, ``none``, ``stopped`` or ``unknown``.

        Called when something of that network ended: a ``run_command``
        returned, a ``start_process`` launch finished (registered or not), or
        a background process was stopped and unregistered. The network is
        released only when none of its commands still runs and the session
        has no registered background process, so a session that ran a command
        once does not hold an anchor (three processes, five descriptors) for the backend's
        whole life (#1410 review S1). It runs on the launcher thread, like
        creation and the fork: a launch either forked before (its command is a
        running member, so the network is kept) or comes after and creates a
        fresh network; it can never fork into the released one.
        """
        def release() -> str:
            with self._lock:
                network = self._networks.get(key)
                if network is None:
                    return "none"
            if network.has_live_members():
                return "kept"
            with self._lock:
                # Registration happens off this thread, so it is read under the
                # lock in the same step that takes the network.
                if any(process.owner_session_id == key for process in self._processes.values()):
                    return "kept"
                if self._networks.get(key) is not network:
                    return "none"
                del self._networks[key]
            status = network.stop()
            if status != "stopped":
                logger.warning("An idle agent network could not be proven stopped (status %s)", status)
            return status

        try:
            return _launcher.run(release)
        except Exception:
            logger.exception("Idle agent network release failed")
            return "unknown"

    def _stop_agent_networks(self, keys: list[str | None] | None = None) -> dict[str | None, str]:
        """Stop the agent networks of ``keys`` (all when None) on the launcher thread; status per key.

        ``none`` when that key had no network. Runs after the caller stopped
        the processes, so nothing waits on a launch here.
        """
        def stop_networks() -> dict[str | None, str]:
            with self._lock:
                wanted = list(self._networks) if keys is None else keys
                taken = {key: self._networks.pop(key, None) for key in wanted}
            results: dict[str | None, str] = {}
            for key, network in taken.items():
                try:
                    results[key] = "none" if network is None else network.stop()
                except Exception:
                    logger.exception("Agent network stop failed")
                    results[key] = "unknown"
            return results

        try:
            return _launcher.run(stop_networks)
        except Exception:
            logger.exception("Agent network stop failed")
            return {key: "unknown" for key in (keys if keys is not None else ["all"])}

    def begin_session_cleanup(self, session_id: str) -> bool:
        with self._lock:
            if session_id in self._stopping_sessions:
                return False
            self._stopping_sessions.add(session_id)
            return True

    def end_session_cleanup(self, session_id: str) -> None:
        with self._lock:
            self._stopping_sessions.discard(session_id)

    def run_command(
        self,
        *,
        command: str,
        args_json: str = "",
        cwd: str = "",
        timeout_seconds: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        executable, args, resolved_cwd = _normalize_command_invocation(
            command=command,
            args_json=args_json,
            cwd=cwd,
        )
        timeout = _normalize_timeout_seconds(timeout_seconds)
        # #1103: fail closed before any worker state exists: no OS sandbox, no command.
        posture = _require_sandbox_posture()
        # #1130: the command joins its session's agent network (one shared
        # network for launches with no session).
        session_id = get_current_session_id()
        ticket = self._enter_launch()
        try:
            worker_root = _worker_runtime_root(uuid.uuid4().hex)
        except BaseException:
            self._finish_launch(ticket)
            raise
        cleanup = OwnedRunCleanup()
        sandbox: _PreparedSandbox | None = None
        try:
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "ok": False,
                    "cancelled": True,
                    "timed_out": False,
                    "exit_code": None,
                    "stdout": "",
                    "stderr": "",
                    "display_command": _display_command([executable, *args]),
                    "cwd": str(resolved_cwd),
                    "timeout_seconds": timeout,
                }
            # #1130: the session's private agent network: its own loopback,
            # shared with this session's background processes, never the host's.
            sandbox = _prepare_sandbox(
                executable, args, resolved_cwd, worker_root, network=self._network_for(session_id, posture),
                session_scoped=session_id is not None, posture=posture,
            )
            # #1329: the sandbox seam gates the spawn; its one check is the last
            # step before the child exists (or it already ran in the approval's
            # admission and is not asked again), and a refusal raises with nothing run.
            _require_sandbox_unless_admitted()
            result = run_owned_argv(
                sandbox.launch.argv,
                cwd=resolved_cwd,
                env=sandbox.env,
                timeout_seconds=timeout,
                cancel_event=cancel_event,
                stdin=subprocess.DEVNULL,
                cleanup=cleanup,
                sandbox=sandbox.launch,
                on_spawn=lambda process, identity: self._spawned(ticket, process, identity),
            )
        except _SandboxStartupFailed as exc:
            if ticket.fenced:
                raise ValueError(_FENCE_STOPPED_MESSAGE) from None
            raise _sandbox_startup_failure(exc.reason, exc.diagnostic) from None
        except BaseException:
            if cleanup.status not in {"not_requested", "stopped"}:
                logger.warning("Command cleanup is %s, retaining worker root %s", cleanup.status, worker_root)
            raise
        finally:
            self._finish_launch(ticket)
            if sandbox is not None:
                sandbox.launch.close()
                # The command is over (reaped above): its network goes once idle.
                self._release_idle_network(session_id)
                token = getattr(sandbox.launch, "token", None)
                if token is not None and cleanup.status in {"not_requested", "stopped"}:
                    # #1129: the supervisor ended the launch's processes when
                    # the command exited; prove it before the token goes.
                    if token.kill_members() == 0:
                        token.remove()
                    else:
                        cleanup.status = "unknown"
            # Preserve the worker root when cleanup is unknown or failed so an
            # operator can inspect the retained state while the detached
            # descendant remains alive.  Successful bounded cleanup reclaims
            # the invocation-scoped root.
            if cleanup.status in {"not_requested", "stopped"}:
                _delete_runtime_dir(worker_root)

        if cleanup.status == "unknown" and result.cleanup_status in {"not_requested", "stopped"}:
            # #1129: a Seatbelt launch whose processes the token kill could not prove gone.
            result = replace(result, cleanup_status="unknown")
        view_summary = sandbox.view_summary if sandbox is not None else {}
        if result.cancelled or result.timed_out:
            return {
                "ok": False,
                "cancelled": result.cancelled,
                "timed_out": result.timed_out,
                "exit_code": result.exit_code,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "display_command": _display_command([executable, *args]),
                "cwd": str(resolved_cwd),
                "timeout_seconds": timeout,
                "cleanup_status": result.cleanup_status,
                "remaining_descendants": result.remaining_descendants,
                "worker_root": (
                    str(worker_root)
                    if result.cleanup_status not in {"not_requested", "stopped"}
                    else None
                ),
                **view_summary,
            }
        hint = (
            {"workspace_view_hint": _READ_ONLY_LEVEL_HINT}
            if result.exit_code != 0 and "Read-only file system" in result.stderr
            else {}
        )
        return {
            "ok": result.exit_code == 0,
            "cancelled": bool(cancel_event is not None and cancel_event.is_set()),
            "timed_out": False,
            "exit_code": result.exit_code,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "display_command": _display_command([executable, *args]),
            "cwd": str(resolved_cwd),
            "timeout_seconds": timeout,
            "cleanup_status": result.cleanup_status,
            "remaining_descendants": result.remaining_descendants,
            "worker_root": (
                str(worker_root)
                if result.cleanup_status not in {"not_requested", "stopped"}
                else None
            ),
            **view_summary,
            **hint,
        }

    def start_process(
        self,
        *,
        command: str,
        args_json: str = "",
        cwd: str = "",
        forward_loopback: bool = False,
        forward_port: int = 0,
    ) -> dict[str, Any]:
        executable, args, resolved_cwd = _normalize_command_invocation(
            command=command,
            args_json=args_json,
            cwd=cwd,
        )
        forward_enabled = _parse_forward_loopback(forward_loopback)
        checked_port = _parse_forward_port(forward_port) if forward_enabled else 0
        if forward_enabled:
            macos_socket_forwarder.validate_loopback_bind(
                macos_socket_forwarder.LOOPBACK_HOST,
                checked_port,
            )
        # #1103: no OS sandbox, no process; decided before any state exists.
        # #1129/#1684: refused on macOS unless governed loopback forwarding is requested.
        posture = (
            _require_sandbox_posture("start_process", forward_loopback=True)
            if forward_enabled
            else _require_sandbox_posture("start_process")
        )
        if forward_enabled and not posture.seatbelt:
            raise ValueError("forward_loopback is only supported on macOS Seatbelt.")
        owner_session_id = get_current_session_id()
        # The sandbox is built and started outside the manager lock (startup
        # reads the guard's report); the launch fence and the registration
        # re-check keep session teardown and workspace swaps from missing it.
        ticket = self._enter_launch(owner_session_id)
        try:
            process_id = uuid.uuid4().hex
            output_path = _process_runtime_root() / f"{process_id}.log"
            worker_root = _worker_runtime_root(process_id)
            loopback_forwarder: macos_socket_forwarder.SyncMacOsLoopbackSocketForwarder | None = None
            forwarded_socket: Path | None = None
            try:
                if posture.seatbelt and forward_enabled:
                    loopback_forwarder = macos_socket_forwarder.SyncMacOsLoopbackSocketForwarder(
                        config=macos_socket_forwarder.ForwarderConfig(bind_port=checked_port),
                        peer_pid_verifier=lambda _pid: False,
                    )
                    forwarded_socket = loopback_forwarder.start().unix_socket_path
                # #1130: background servers run in the session's private agent
                # network, where this session's commands reach them on 127.0.0.1.
                if forwarded_socket is not None:
                    sandbox = _prepare_sandbox(
                        executable, args, resolved_cwd, worker_root,
                        network=self._network_for(owner_session_id, posture),
                        session_scoped=owner_session_id is not None, posture=posture,
                        forwarded_socket=forwarded_socket,
                    )
                    launch_token = getattr(sandbox.launch, "token", None)
                    if loopback_forwarder is not None and launch_token is not None:
                        tok_path = launch_token.path
                        tok_canary = launch_token.canary

                        def _verify_peer(peer_pid: int) -> bool:
                            return seatbelt_supervisor.is_member(peer_pid, tok_path, tok_canary)

                        loopback_forwarder.set_peer_pid_verifier(_verify_peer)
                else:
                    sandbox = _prepare_sandbox(
                        executable, args, resolved_cwd, worker_root,
                        network=self._network_for(owner_session_id, posture),
                        session_scoped=owner_session_id is not None, posture=posture,
                    )
            except BaseException:
                if loopback_forwarder is not None:
                    loopback_forwarder.close()
                _delete_runtime_dir(worker_root)
                raise
            popen: subprocess.Popen[Any] | None = None
            leader_identity: _ProcessLeaderIdentity | None = None
            try:
                # #1329: the sandbox seam gates the spawn; its one check is
                # the last step, before the log file or the child exists (or
                # it already ran in the approval's admission and is not asked again).
                _require_sandbox_unless_admitted()
                self._claim_fork(ticket)
                output_fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(output_fd, "w", encoding="utf-8", errors="replace") as output_stream:
                    popen = _spawn_sandboxed(
                        sandbox.launch.argv,
                        network=sandbox.launch.network,
                        seatbelt_token=getattr(sandbox.launch, "token", None),
                        cwd=str(resolved_cwd),
                        stdout=output_stream,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                        text=True,
                        shell=False,
                        env=sandbox.env,
                        start_new_session=True,
                        pass_fds=sandbox.launch.pass_fds,
                    )
                sandbox.launch.close_child_fds()
                leader_identity = _capture_process_identity(popen)
                if not self._spawned(ticket, popen, leader_identity):
                    raise ValueError(_SESSION_STOPPED_MESSAGE)
                # No deadline: the launch ends on the guard's report, or on
                # EOF once bwrap and the guard are gone (a stop, the fence or
                # a failed start all end it that way).
                startup = process_sandbox.await_startup(popen, sandbox.launch.status_read_fd)
                refusal: Exception | None = None
                managed: ManagedProcess | None = None
                if startup is not None:
                    # A launch this manager stopped (fence, session teardown)
                    # is reported as that stop; the cached probe stays valid.
                    if ticket.fenced:
                        refusal = ValueError(_FENCE_STOPPED_MESSAGE)
                    elif ticket.session_stopped:
                        refusal = ValueError(_SESSION_STOPPED_MESSAGE)
                    else:
                        diagnostic, _truncated = _tail_text(output_path, max_chars=4000)
                        refusal = _sandbox_startup_failure(startup, diagnostic)
                else:
                    descendant_identities = _snapshot_process_descendants(popen, leader_identity)
                    managed = ManagedProcess(
                        process_id=process_id,
                        popen=popen,
                        command=executable,
                        args=args,
                        cwd=str(resolved_cwd),
                        output_path=output_path,
                        worker_root=worker_root,
                        started_at=_utc_now(),
                        owner_session_id=owner_session_id,
                        process_group_id=leader_identity.process_group_id if leader_identity else None,
                        leader_identity=leader_identity,
                        descendant_identities=descendant_identities,
                        network_egress=posture.egress,
                        loopback_forwarder=loopback_forwarder,
                    )
                    with self._lock:
                        if ticket.fenced:
                            refusal = ValueError(_FENCE_STOPPED_MESSAGE)
                        elif owner_session_id is not None and owner_session_id in self._stopping_sessions:
                            refusal = ValueError(
                                "session cleanup is in progress; start_process is temporarily unavailable."
                            )
                        else:
                            # Registered and out of the in-flight set in one
                            # step, so a stop-all sees it in exactly one of them.
                            self._processes[process_id] = managed
                            self._inflight.pop(popen.pid, None)
                if refusal is not None:
                    raise refusal
            except BaseException:
                # Anything after the fork that did not register the process
                # stops it here (#1399 review S3): an unregistered child must
                # never outlive this call. Nothing forked: just reclaim.
                if loopback_forwarder is not None:
                    loopback_forwarder.close()
                if ticket.manager_stopping:
                    # The manager's own stop of this launch is in progress;
                    # its outcome decides the cleanup (it ends: the stop is
                    # bounded by the group kill's own reap bound).
                    ticket.stop_done.wait()
                stopped = (popen is None or ticket.stop_status == "stopped"
                           or _stop_unregistered_child(popen, leader_identity))
                if ticket.session_stopped and not ticket.manager_stopping:
                    # A teardown marked this launch while it forked and waits
                    # for this, its real outcome.
                    ticket.stop_status = "stopped" if stopped else "unknown"
                    ticket.stop_done.set()
                if stopped:
                    try:
                        output_path.unlink(missing_ok=True)
                    except OSError:
                        logger.debug("Failed to delete process log %s", output_path, exc_info=True)
                    _delete_runtime_dir(worker_root)
                    token = getattr(sandbox.launch, "token", None) if sandbox is not None else None
                    if token is not None and token.kill_members() == 0:
                        # #1129: a refused macOS launch leaves no token behind.
                        token.remove()
                raise
            finally:
                sandbox.launch.close()
                # A refused or failed launch leaves nothing in its network; a
                # registered one keeps it (the release checks both).
                self._release_idle_network(owner_session_id)
        finally:
            self._finish_launch(ticket)
        return {**managed.status_payload(), **sandbox.view_summary}

    def list_processes(self) -> list[dict[str, Any]]:
        session_id = get_current_session_id()
        with self._lock:
            visible = [
                process
                for process in self._processes.values()
                if self._is_visible_to_session(process, session_id)
            ]
        for process in visible:
            self._cleanup_worker_if_exited(process)
        return self._sorted_process_payloads(visible)

    def list_all_processes(self) -> list[dict[str, Any]]:
        with self._lock:
            processes = list(self._processes.values())
        for process in processes:
            self._cleanup_worker_if_exited(process)
        return self._sorted_process_payloads(processes)

    def read_process_output(self, process_id: str, *, max_chars: int = _PROCESS_OUTPUT_DEFAULT) -> dict[str, Any] | None:
        session_id = get_current_session_id()
        with self._lock:
            process = self._processes.get(process_id)
        if process is None or not self._is_visible_to_session(process, session_id):
            return None
        self._cleanup_worker_if_exited(process)
        bounded = max(1, min(max_chars, _PROCESS_OUTPUT_MAX))
        output, truncated = _tail_text(process.output_path, max_chars=bounded)
        payload = process.status_payload()
        payload.update(
            {
                "output": output,
                "truncated": truncated,
                "output_chars": len(output),
            }
        )
        return payload

    def stop_process(self, process_id: str, *, force: bool = False) -> dict[str, Any] | None:
        session_id = get_current_session_id()
        with self._lock:
            process = self._processes.get(process_id)
            if process is None or not self._is_visible_to_session(process, session_id):
                return None
            if (
                process.owner_session_id is not None
                and process.owner_session_id in self._stopping_sessions
            ):
                raise SessionCleanupInProgressError("session cleanup is in progress")
            if process.stop_claimed:
                payload = process.status_payload()
                payload.update(
                    {
                        "stop_requested": True,
                        "stopped": False,
                        "cleanup_status": "conflict",
                        "remaining_descendants": None,
                        "registry_removed": False,
                        "artifacts_removed": False,
                    }
                )
                return payload
            process.stop_claimed = True
            process.stop_requested = True

        try:
            payload = self._stop_managed_process(process, force=force)
        except Exception as exc:
            logger.exception("Managed process cleanup failed for %s", process_id)
            process.cleanup_status = "failed"
            payload = process.status_payload()
            payload.update(
                {
                    "stop_requested": True,
                    "stopped": False,
                    "cleanup_status": "failed",
                    "remaining_descendants": None,
                    "cleanup_error": type(exc).__name__,
                }
            )

        artifacts_removed = False
        if payload["cleanup_status"] == "stopped":
            try:
                artifacts_removed = self._delete_process_artifacts(process)
            except Exception as exc:
                logger.exception("Managed process artifact cleanup failed for %s", process_id)
                payload["cleanup_error"] = type(exc).__name__
            if not artifacts_removed:
                process.cleanup_status = "failed"
                payload.update(
                    {
                        "stopped": False,
                        "cleanup_status": "failed",
                    }
                )

        if payload["cleanup_status"] == "stopped" and artifacts_removed:
            with self._lock:
                removed = self._processes.pop(process_id, None) is process
                process.stop_claimed = False
            payload["registry_removed"] = removed
            payload["artifacts_removed"] = True
            # #1130: the session's network goes once nothing else uses it.
            self._release_idle_network(process.owner_session_id)
            return payload

        with self._lock:
            process.stop_claimed = False
        payload["registry_removed"] = False
        payload["artifacts_removed"] = artifacts_removed
        return payload

    def reset_for_tests(self) -> None:
        with self._lock:
            processes = list(self._processes.values())
        for process in processes:
            try:
                self._stop_managed_process(process, force=True)
            except Exception:
                logger.debug("Failed to stop test process %s", process.process_id, exc_info=True)
            self._delete_process_artifacts(process)
        self._stop_agent_networks()
        with self._lock:
            self._processes.clear()
            self._inflight.clear()
            self._stopping_sessions.clear()
            self._last_session_cleanup_receipt = None

    def stop_processes_for_session(
        self,
        session_id: str,
        *,
        cleanup_fence_held: bool = False,
        fail_closed: bool = False,
    ) -> int:
        """Stop session-owned processes while retaining a teardown fence.

        ``SessionManager.delete`` holds the fence across memory flush and the
        database transaction, so it passes ``cleanup_fence_held=True``.  Direct
        callers acquire and release their own fence.  ``fail_closed`` is used
        by session deletion to turn an unknown, failed, or conflicting process
        stop into a transaction failure rather than deleting the session while
        a retained handle may still be live.  The optional arguments are
        intentionally keyword-only to preserve the existing public call shape.
        """
        fence_acquired = False
        if cleanup_fence_held:
            with self._lock:
                if session_id not in self._stopping_sessions:
                    raise RuntimeError("session cleanup fence must be held by the caller")
        else:
            fence_acquired = self.begin_session_cleanup(session_id)
            if not fence_acquired:
                with self._lock:
                    self._last_session_cleanup_receipt = {
                        "session_id": session_id,
                        "requested": 0,
                        "stopped": 0,
                        "unknown": 0,
                        "failed": 0,
                        "conflict": 1,
                    }
                raise RuntimeError("session cleanup is already in progress")

        processes: list[ManagedProcess] = []
        claimed: list[ManagedProcess] = []
        inflight: list[_LaunchTicket] = []
        unforked: list[_LaunchTicket] = []
        conflicts = 0
        stopped_count = 0
        unknown_count = 0
        failed_count = 0
        processed_count = 0
        try:
            with self._lock:
                processes = [
                    process
                    for process in self._processes.values()
                    if process.owner_session_id == session_id
                ]
                # A start_process of this session still waiting for its
                # guard has no startup deadline (#1399 review S1): teardown
                # ends it, and its caller reports the stop.
                inflight = [ticket for ticket in self._inflight.values()
                            if ticket.owner_session_id == session_id]
                for ticket in inflight:
                    ticket.session_stopped = True
                    ticket.manager_stopping = True
                # Launches of this session not registered yet (#1399
                # re-review): marked here. One not yet forking refuses before
                # its fork; one forking stops its own child, and this
                # teardown waits below for that stop's real outcome.
                unforked = [ticket for ticket in self._open_tickets.values()
                            if ticket.owner_session_id == session_id]
                for ticket in unforked:
                    ticket.session_stopped = True
                for process in processes:
                    if process.stop_claimed:
                        conflicts += 1
                        continue
                    process.stop_claimed = True
                    process.stop_requested = True
                    claimed.append(process)

            for ticket in unforked:
                if ticket.forking:
                    # Ends: the launch's window from fork to its self-stop
                    # holds no wait on the child beyond the group kill's
                    # own reap bound.
                    ticket.stop_done.wait()
                    status = ticket.stop_status or "failed"
                else:
                    status = "stopped"  # can never fork: refused under the same lock
                stopped_count += status == "stopped"
                unknown_count += status == "unknown"
                failed_count += status not in {"stopped", "unknown"}
            for ticket in inflight:
                status = _stop_inflight_launch(ticket)
                stopped_count += status == "stopped"
                unknown_count += status == "unknown"
                failed_count += status not in {"stopped", "unknown"}
            for process in claimed:
                try:
                    payload = self._stop_managed_process(process, force=True)
                except Exception as exc:
                    logger.exception("Session process cleanup failed for %s", process.process_id)
                    process.cleanup_status = "failed"
                    payload = {
                        "cleanup_status": "failed",
                        "cleanup_error": type(exc).__name__,
                    }

                artifacts_removed = False
                if payload["cleanup_status"] == "stopped":
                    try:
                        artifacts_removed = self._delete_process_artifacts(process)
                    except Exception:
                        logger.exception("Session process artifact cleanup failed for %s", process.process_id)
                    if not artifacts_removed:
                        process.cleanup_status = "failed"
                        payload["cleanup_status"] = "failed"

                if payload["cleanup_status"] == "stopped" and artifacts_removed:
                    with self._lock:
                        self._processes.pop(process.process_id, None)
                        process.stop_claimed = False
                    stopped_count += 1
                else:
                    if payload["cleanup_status"] == "unknown":
                        unknown_count += 1
                    else:
                        failed_count += 1
                    with self._lock:
                        process.stop_claimed = False
                processed_count += 1
        except Exception:
            # Keep the receipt truthful if an unexpected manager failure stops
            # the bounded loop before all claims were visited.
            failed_count += max(0, len(claimed) - processed_count)
            raise
        finally:
            # #1130: then the session's agent network, while the teardown
            # fence still refuses new networks for this session.
            network_status = self._stop_agent_networks([session_id]).get(session_id, "unknown")
            with self._lock:
                for process in claimed:
                    if process.process_id in self._processes:
                        process.stop_claimed = False
                receipt = {
                    "session_id": session_id,
                    "requested": len(processes) + len(inflight) + len(unforked),
                    "stopped": stopped_count,
                    "unknown": unknown_count,
                    "failed": failed_count,
                    "conflict": conflicts,
                    "agent_network": network_status,
                }
                self._last_session_cleanup_receipt = receipt
            if fence_acquired:
                self.end_session_cleanup(session_id)
        if fail_closed and (unknown_count or failed_count or conflicts or network_status == "unknown"):
            raise SessionProcessCleanupError(receipt)
        return len(processes) + len(inflight) + len(unforked)


process_runtime_manager = ProcessRuntimeManager()


class RunCommandTool(Tool):
    skip_forward_signature_validation = True

    def __init__(self) -> None:
        super().__init__()
        self.name = "run_command"
        self.description = (
            "Run an approved workspace-scoped command inside Seraph's OS process sandbox and return its output."
        )
        self.inputs = {
            "command": {"type": "string", "description": "Allowlisted executable name; workspace scripts must be interpreter arguments."},
            "args_json": {"type": "string", "description": "JSON array of command arguments.", "nullable": True},
            "cwd": {"type": "string", "description": "Workspace-relative working directory.", "nullable": True},
            "timeout_seconds": {"type": "integer", "description": "Execution timeout in seconds.", "nullable": True},
        }
        self.output_type = "string"
        self.is_initialized = True

    def forward(self, command: str, args_json: str = "", cwd: str = "", timeout_seconds: int = 30) -> str:
        return self.__call__(command=command, args_json=args_json, cwd=cwd, timeout_seconds=timeout_seconds)

    def __call__(self, *args, sanitize_inputs_outputs: bool = False, **kwargs):
        arguments = self._normalize_invocation(args, kwargs)
        try:
            result = process_runtime_manager.run_command(**arguments)
        except ValueError as exc:
            _run_command_audit_payload.set(None)
            return f"Error: {exc}"

        output = result["stdout"]
        if result["stderr"]:
            output = output + ("\n" if output and not output.endswith("\n") else "") + "--- stderr ---\n" + result["stderr"]
        rendered_output, truncated = _truncate_output(output)
        if result.get("workspace_view_hint"):
            rendered_output = rendered_output + ("\n" if rendered_output else "") + result["workspace_view_hint"]

        _run_command_audit_payload.set((
            f"run_command finished with exit_code={result['exit_code'] if result['exit_code'] is not None else 'timeout'}",
            {
                "command": result["display_command"],
                "cwd": result["cwd"],
                "exit_code": result["exit_code"],
                "timed_out": result["timed_out"],
                "cleanup_status": result["cleanup_status"],
                "remaining_descendants": result.get("remaining_descendants"),
                "worker_root": result.get("worker_root"),
                "stdout_chars": len(result["stdout"]),
                "stderr_chars": len(result["stderr"]),
                "output_truncated": truncated,
                "workspace_view_sha256": result.get("workspace_view_sha256"),
                "network_namespace": result.get("network_namespace"),
            },
        ))

        if result["timed_out"]:
            if result.get("cleanup_status") not in {"not_requested", "stopped"}:
                return (
                    f"Error: command timed out after {result['timeout_seconds']}s; "
                    f"cleanup_status={result.get('cleanup_status', 'unknown')} "
                    f"(worker state retained at {result.get('worker_root', 'unknown')})."
                )
            return f"Error: command timed out after {result['timeout_seconds']}s."
        if result.get("cancelled") and result.get("cleanup_status") not in {"not_requested", "stopped"}:
            return (
                "Error: command cancellation cleanup is "
                f"{result.get('cleanup_status', 'unknown')} "
                f"(worker state retained at {result.get('worker_root', 'unknown')})."
            )
        if result["exit_code"] == 0:
            return rendered_output if rendered_output else "(no output)"
        return (
            f"Exit code {result['exit_code']}:\n{rendered_output}"
            if rendered_output
            else f"Execution failed with exit code {result['exit_code']}."
        )

    def get_audit_result_payload(self, _arguments: dict[str, Any], _result: Any) -> tuple[str, dict[str, Any]] | None:
        payload = _run_command_audit_payload.get()
        _run_command_audit_payload.set(None)
        return payload

    def get_audit_call_payload(self, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        sanitized = self.get_audit_arguments(arguments)
        return (
            f"Calling tool: run_command(command={sanitized.get('command', 'unknown')}, argc={sanitized.get('arg_count', 0)})",
            {"arguments": sanitized},
        )

    def get_audit_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return _sanitized_process_arguments(arguments)

    def get_approval_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return _process_approval_context(
            "run_command",
            arguments,
            persistent_background_execution=False,
        )

    def get_approval_preflight_error(self, _arguments: dict[str, Any]) -> str | None:
        return _sandbox_preflight_error()

    def get_capability_admission(self, arguments: dict[str, Any]) -> Callable[[], None]:
        return process_call_admission(arguments)

    def _normalize_invocation(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        if len(args) == 1 and not kwargs and isinstance(args[0], dict):
            payload = dict(args[0])
        else:
            payload = dict(kwargs)
        return {
            "command": str(payload.get("command", "") or "").strip(),
            "args_json": str(payload.get("args_json", "") or ""),
            "cwd": str(payload.get("cwd", "") or ""),
            "timeout_seconds": payload.get("timeout_seconds", 30),
        }


class StartProcessTool(Tool):
    skip_forward_signature_validation = True

    def __init__(self) -> None:
        super().__init__()
        self.name = "start_process"
        self.description = "Start an approved workspace-scoped background process inside Seraph's OS process sandbox."
        self.inputs = {
            "command": {"type": "string", "description": "Allowlisted executable name; workspace scripts must be interpreter arguments."},
            "args_json": {"type": "string", "description": "JSON array of command arguments.", "nullable": True},
            "cwd": {"type": "string", "description": "Workspace-relative working directory.", "nullable": True},
            "forward_loopback": {
                "type": "boolean",
                "description": "On macOS Seatbelt, allocate a governed 127.0.0.1 <-> Unix-socket forwarder exposed via SERAPH_FORWARDED_SOCKET.",
                "nullable": True,
            },
            "forward_port": {
                "type": "integer",
                "description": "Optional host loopback port (0 for ephemeral; reserved Seraph ports are refused) when forward_loopback is true.",
                "nullable": True,
            },
        }
        self.output_type = "string"
        self.is_initialized = True

    def forward(
        self,
        command: str,
        args_json: str = "",
        cwd: str = "",
        forward_loopback: bool = False,
        forward_port: int = 0,
    ) -> str:
        return self.__call__(
            command=command,
            args_json=args_json,
            cwd=cwd,
            forward_loopback=forward_loopback,
            forward_port=forward_port,
        )

    def __call__(self, *args, sanitize_inputs_outputs: bool = False, **kwargs):
        arguments = self._normalize_invocation(args, kwargs)
        try:
            payload = process_runtime_manager.start_process(**arguments)
        except ValueError as exc:
            _start_process_audit_payload.set(None)
            return f"Error: {exc}"

        forwarded = payload.get("forwarded_loopback")
        audit_details: dict[str, Any] = {
            "process_id": payload["process_id"],
            "pid": payload["pid"],
            "command": payload["command"],
            "cwd": payload["cwd"],
            "leader_identity_verified": payload["leader_identity_verified"],
        }
        if isinstance(forwarded, dict):
            audit_details["forwarded_loopback_port"] = forwarded.get("port")
        _start_process_audit_payload.set((
            f"start_process launched {Path(payload['command']).name} as {payload['process_id']}",
            audit_details,
        ))
        if isinstance(forwarded, dict) and forwarded.get("port"):
            return (
                f"Started process '{Path(payload['command']).name}' "
                f"(process={payload['process_id']}, pid={payload['pid']}, "
                f"loopback={forwarded.get('host', '127.0.0.1')}:{forwarded['port']})."
            )
        return (
            f"Started process '{Path(payload['command']).name}' "
            f"(process={payload['process_id']}, pid={payload['pid']})."
        )

    def get_audit_result_payload(self, _arguments: dict[str, Any], _result: Any) -> tuple[str, dict[str, Any]] | None:
        payload = _start_process_audit_payload.get()
        _start_process_audit_payload.set(None)
        return payload

    def get_audit_call_payload(self, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        sanitized = self.get_audit_arguments(arguments)
        return (
            f"Calling tool: start_process(command={sanitized.get('command', 'unknown')}, argc={sanitized.get('arg_count', 0)})",
            {"arguments": sanitized},
        )

    def get_audit_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return _sanitized_process_arguments(arguments)

    def get_approval_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return _process_approval_context(
            "start_process",
            arguments,
            persistent_background_execution=True,
        )

    def get_approval_preflight_error(self, arguments: dict[str, Any]) -> str | None:
        return _sandbox_preflight_error("start_process", arguments=arguments)

    def get_capability_admission(self, arguments: dict[str, Any]) -> Callable[[], None]:
        return process_call_admission(arguments, "start_process")

    def _normalize_invocation(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        if len(args) == 1 and not kwargs and isinstance(args[0], dict):
            payload = dict(args[0])
        else:
            payload = dict(kwargs)
        return {
            "command": str(payload.get("command", "") or "").strip(),
            "args_json": str(payload.get("args_json", "") or ""),
            "cwd": str(payload.get("cwd", "") or ""),
            "forward_loopback": payload.get("forward_loopback", False),
            "forward_port": payload.get("forward_port", 0),
        }


class ListProcessesTool(Tool):
    skip_forward_signature_validation = True

    def __init__(self) -> None:
        super().__init__()
        self.name = "list_processes"
        self.description = "List background processes started through the Seraph runtime process manager."
        self.inputs = {}
        self.output_type = "string"
        self.is_initialized = True

    def forward(self) -> str:
        return self.__call__()

    def __call__(self, *args, sanitize_inputs_outputs: bool = False, **kwargs):
        processes = process_runtime_manager.list_processes()
        _list_processes_audit_payload.set((
            f"list_processes returned {len(processes)} processes",
            {"process_count": len(processes)},
        ))
        if not processes:
            return "No managed processes."
        lines: list[str] = []
        for index, process in enumerate(processes, start=1):
            line = (
                f"{index}. {Path(process['command']).name} "
                f"(process={process['process_id']}, pid={process['pid']}, status={process['status']}"
            )
            if process["exit_code"] is not None:
                line += f", exit_code={process['exit_code']}"
            line += f", cwd={process['cwd']})"
            lines.append(line)
        return "\n".join(lines)

    def get_audit_result_payload(self, _arguments: dict[str, Any], _result: Any) -> tuple[str, dict[str, Any]] | None:
        payload = _list_processes_audit_payload.get()
        _list_processes_audit_payload.set(None)
        return payload

    def get_approval_context(self, _arguments: dict[str, Any]) -> dict[str, Any]:
        return _process_approval_context(
            "list_processes",
            {},
            persistent_background_execution=False,
        )


class ReadProcessOutputTool(Tool):
    skip_forward_signature_validation = True

    def __init__(self) -> None:
        super().__init__()
        self.name = "read_process_output"
        self.description = "Read the recent combined stdout/stderr output for a managed background process."
        self.inputs = {
            "process_id": {"type": "string", "description": "Managed process id returned by start_process."},
            "max_chars": {"type": "integer", "description": "Maximum number of characters to read.", "nullable": True},
        }
        self.output_type = "string"
        self.is_initialized = True

    def forward(self, process_id: str, max_chars: int = _PROCESS_OUTPUT_DEFAULT) -> str:
        return self.__call__(process_id=process_id, max_chars=max_chars)

    def __call__(self, *args, sanitize_inputs_outputs: bool = False, **kwargs):
        arguments = self._normalize_invocation(args, kwargs)
        payload = process_runtime_manager.read_process_output(**arguments)
        if payload is None:
            _read_process_output_audit_payload.set(None)
            return f"Error: Process '{arguments['process_id']}' was not found."

        _read_process_output_audit_payload.set((
            f"read_process_output returned {payload['output_chars']} chars for {payload['process_id']}",
            {
                "process_id": payload["process_id"],
                "status": payload["status"],
                "exit_code": payload["exit_code"],
                "output_chars": payload["output_chars"],
                "truncated": payload["truncated"],
            },
        ))

        if not payload["output"]:
            return f"Process '{payload['process_id']}' has no output yet."
        return payload["output"]

    def get_audit_result_payload(self, _arguments: dict[str, Any], _result: Any) -> tuple[str, dict[str, Any]] | None:
        payload = _read_process_output_audit_payload.get()
        _read_process_output_audit_payload.set(None)
        return payload

    def get_audit_call_payload(self, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        sanitized = self.get_audit_arguments(arguments)
        return (
            f"Calling tool: read_process_output(process={sanitized.get('process_id', 'unknown')})",
            {"arguments": sanitized},
        )

    def get_audit_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return _sanitized_process_arguments(arguments)

    def get_approval_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return _process_approval_context(
            "read_process_output",
            arguments,
            persistent_background_execution=False,
        )

    def _normalize_invocation(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        if len(args) == 1 and not kwargs and isinstance(args[0], dict):
            payload = dict(args[0])
        else:
            payload = dict(kwargs)
        return {
            "process_id": str(payload.get("process_id", "") or "").strip(),
            "max_chars": int(payload.get("max_chars", _PROCESS_OUTPUT_DEFAULT) or _PROCESS_OUTPUT_DEFAULT),
        }


class StopProcessTool(Tool):
    skip_forward_signature_validation = True

    def __init__(self) -> None:
        super().__init__()
        self.name = "stop_process"
        self.description = "Stop a managed background process inside the Seraph runtime container."
        self.inputs = {
            "process_id": {"type": "string", "description": "Managed process id returned by start_process."},
            "force": {"type": "boolean", "description": "Kill the process immediately instead of terminating it.", "nullable": True},
        }
        self.output_type = "string"
        self.is_initialized = True

    def forward(self, process_id: str, force: bool = False) -> str:
        return self.__call__(process_id=process_id, force=force)

    def __call__(self, *args, sanitize_inputs_outputs: bool = False, **kwargs):
        arguments = self._normalize_invocation(args, kwargs)
        try:
            payload = process_runtime_manager.stop_process(**arguments)
        except SessionCleanupInProgressError as exc:
            _stop_process_audit_payload.set((
                f"stop_process conflict {arguments['process_id']}",
                {
                    "process_id": arguments["process_id"],
                    "forced": bool(arguments.get("force", False)),
                    "stopped": False,
                    "cleanup_status": "conflict",
                    "cleanup_conflict": "session_cleanup_in_progress",
                    "remaining_descendants": None,
                    "registry_removed": False,
                    "artifacts_removed": False,
                },
            ))
            return f"Stop for process '{arguments['process_id']}' blocked: {exc}."
        if payload is None:
            _stop_process_audit_payload.set(None)
            return f"Error: Process '{arguments['process_id']}' was not found."

        _stop_process_audit_payload.set((
            f"stop_process {payload['cleanup_status']} {payload['process_id']}",
            {
                "process_id": payload["process_id"],
                "pid": payload["pid"],
                "exit_code": payload["exit_code"],
                "forced": bool(arguments.get("force", False)),
                "stopped": payload["stopped"],
                "cleanup_status": payload["cleanup_status"],
                "cleanup_conflict": payload.get("cleanup_conflict"),
                "remaining_descendants": payload["remaining_descendants"],
                "registry_removed": payload["registry_removed"],
                "artifacts_removed": payload["artifacts_removed"],
            },
        ))
        if payload["cleanup_status"] == "conflict":
            return f"Stop for process '{payload['process_id']}' is already in progress."
        if payload["cleanup_status"] != "stopped":
            return (
                f"Stop requested for process '{payload['process_id']}' but cleanup_status="
                f"{payload['cleanup_status']} (handle and artifacts retained)."
            )
        return (
            f"Stopped process '{payload['process_id']}' with exit_code={payload['exit_code']} "
            f"(remaining_descendants={payload['remaining_descendants']})."
        )

    def get_audit_result_payload(self, _arguments: dict[str, Any], _result: Any) -> tuple[str, dict[str, Any]] | None:
        payload = _stop_process_audit_payload.get()
        _stop_process_audit_payload.set(None)
        return payload

    def get_audit_call_payload(self, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        sanitized = self.get_audit_arguments(arguments)
        return (
            f"Calling tool: stop_process(process={sanitized.get('process_id', 'unknown')})",
            {"arguments": sanitized},
        )

    def get_audit_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return _sanitized_process_arguments(arguments)

    def get_approval_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return _process_approval_context(
            "stop_process",
            arguments,
            persistent_background_execution=False,
        )

    def _normalize_invocation(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        if len(args) == 1 and not kwargs and isinstance(args[0], dict):
            payload = dict(args[0])
        else:
            payload = dict(kwargs)
        return {
            "process_id": str(payload.get("process_id", "") or "").strip(),
            "force": bool(payload.get("force", False)),
        }


run_command = RunCommandTool()
start_process = StartProcessTool()
list_processes = ListProcessesTool()
read_process_output = ReadProcessOutputTool()
stop_process = StopProcessTool()

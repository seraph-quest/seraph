"""Bounded local backup/restore lifecycle for the canonical workspace.

This module is deliberately a preparation slice for #742.  It owns no
scheduler or application lifecycle.  A caller supplies the already resolved
workspace registry; this module derives sibling archive/staging directories
from that one root and never treats either sibling as an active workspace.

Archives are versioned ZIP containers.  ``manifest.json`` contains the
registry's redacted inventory and per-member checksums.  Canonical files are
stored under ``payload/``.  Secret/recovery files, derived indexes, caches, and
disposable files are represented as metadata only; secret material is
preserved from the active workspace during a restore and is never serialized.

Restore journals are also bounded, self-checksummed state records.  Recovery
validates their identity, sidecar names, and state before moving a workspace
root; a damaged or unknown journal state fails closed instead of being treated
as an already-completed operation.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import functools
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import uuid
import zipfile
from typing import Any, Callable
from urllib.parse import quote

from src.workspace.state_registry import (
    REBUILT_DIRECTORIES,
    UnarchivableNameError,
    VAULT_KEY_PATH,
    WorkspaceStateError,
    WorkspaceStateClass,
    WorkspaceStateRegistry,
    WorkspaceRootKind,
    WORK_BOARD_INPUT_ARTIFACT_TABLE,
    WORK_BOARD_ROUTINE_BINDING_TABLE,
    canonical_workspace_root,
    canonical_workspace_root_identity,
    secret_file_required,
    _canonical_json,
    _sha256_bytes,
    work_board_input_artifact_contract,
    work_board_routine_binding_contract,
)


ARCHIVE_FORMAT = "seraph.workspace.backup"
ARCHIVE_VERSION = 1
JOURNAL_VERSION = 2
MANIFEST_MEMBER = "manifest.json"
PAYLOAD_PREFIX = "payload/"
SYNTHETIC_MARKER_BYTES = b"seraph-synthetic-workspace-v1\n"
DEFAULT_RETENTION = 3
MAX_ARCHIVE_MEMBER_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 4096
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_JOURNAL_BYTES = 1024 * 1024
_OWNER_LOCK_LOGICAL_PATH = ".seraph-workspace-maintenance.lock"
# What ``retain_inference_accounting`` replaces in a staged database.
_RETAINED_LEDGER_TABLES = frozenset({"inference_accounting_owners", "inference_cost_reservations"})
_LIFECYCLE_FENCE_DEPTH: ContextVar[int] = ContextVar(
    "workspace_lifecycle_fence_depth",
    default=0,
)
_SECRET_STATE_CLASSES = frozenset(
    {WorkspaceStateClass.SECRET.value, WorkspaceStateClass.SECRET_RECOVERY.value}
)
_ARCHIVEABLE_STATE_CLASSES = frozenset({WorkspaceStateClass.CANONICAL.value})
_RESTORE_ID_PATTERN = re.compile(r"^restore-[a-z0-9][a-z0-9-]{7,79}$")
_DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_JOURNAL_STATUSES = frozenset(
    {
        "staged",
        "active_moved",
        "promoted",
        "recovered_promoted",
        "recovered_rollback",
        "staging_discarded",
        "rollback_active_moved",
        "rolled_back",
    }
)
_RECOVERY_IN_FLIGHT_STATUSES = frozenset({"staged", "active_moved", "rollback_active_moved"})
_REMOVING_PREFIX = ".removing-"
_PROMOTED_STATUSES = frozenset({"promoted", "recovered_promoted"})
_SETTLED_STATUSES = frozenset({"recovered_rollback", "staging_discarded", "rolled_back"})
_RECEIPT_SECRET_PATTERN = re.compile(
    r"(?:secret|password|credential|api[_-]?key|private[_-]?key|authorization|bearer|cookie|token)",
    re.IGNORECASE,
)
_SAFE_RECEIPT_SECRET_IDENTIFIERS = frozenset({"google_calendar_token.json"})


# Derived directories a restore leaves empty: the runtime rebuilds them or runs
# without them. No archive holds their files, and an empty subdirectory would look
# like a damaged index, so nothing below them is recreated (#1138).


def reset_on_restore(logical_path: str) -> bool:
    """Whether a path lies below a derived directory that a restore leaves empty."""
    return logical_path.startswith(tuple(f"{name}/" for name in REBUILT_DIRECTORIES))


class WorkspaceLifecycleError(WorkspaceStateError):
    """Base error for an unsafe or incomplete workspace lifecycle operation."""


class InvalidWorkspaceArchiveError(WorkspaceLifecycleError):
    """Raised when a backup archive is corrupt, incomplete, or unsupported."""


class MissingSecretMaterialError(WorkspaceLifecycleError):
    """Raised when a restore cannot preserve required active secret material."""


class InterruptedWorkspaceRestore(WorkspaceLifecycleError):
    """Raised by the testable interruption hook after the active root moved."""


@contextmanager
def lifecycle_fence_marker():
    """Mark lifecycle code as running under the production maintenance fence."""
    token = _LIFECYCLE_FENCE_DEPTH.set(_LIFECYCLE_FENCE_DEPTH.get() + 1)
    try:
        yield
    finally:
        _LIFECYCLE_FENCE_DEPTH.reset(token)


def _require_production_fence(registry: WorkspaceStateRegistry) -> None:
    if (
        registry.config.identity.root_kind is WorkspaceRootKind.PRODUCTION
        and _LIFECYCLE_FENCE_DEPTH.get() <= 0
    ):
        raise WorkspaceLifecycleError(
            "production workspace lifecycle requires the maintenance fence"
        )


@dataclass(frozen=True)
class _LoadedArchive:
    path: Path
    manifest: dict[str, Any]
    payloads: dict[str, bytes]


def _digest_json(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _refresh_manifest_digest(manifest: dict[str, Any]) -> None:
    """Refresh the self-checksum after changing a manifest body in memory."""
    body = dict(manifest)
    body.pop("manifest_sha256", None)
    manifest["manifest_sha256"] = _digest_json(body)


def _validate_manifest_digest(manifest: dict[str, Any], *, label: str) -> None:
    digest_body = dict(manifest)
    actual_digest = digest_body.pop("manifest_sha256", None)
    if not isinstance(actual_digest, str) or _digest_json(digest_body) != actual_digest:
        raise InvalidWorkspaceArchiveError(f"{label} checksum mismatch")


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _root_name(root: Path) -> str:
    name = root.name
    if not name or name in {".", ".."}:
        raise WorkspaceLifecycleError("workspace root must have a safe directory name")
    return name


def workspace_backup_dir(root: str | os.PathLike[str]) -> Path:
    """Return the derived sibling directory for archives and restore records."""
    resolved = canonical_workspace_root(root)
    return resolved.parent / f"{_root_name(resolved)}.backups"


def workspace_restore_staging_dir(root: str | os.PathLike[str]) -> Path:
    """Return the derived sibling directory for staged restore roots."""
    resolved = canonical_workspace_root(root)
    return resolved.parent / f"{_root_name(resolved)}.restore-staging"


def _registry_root(root: Path, registry: WorkspaceStateRegistry) -> None:
    configured = canonical_workspace_root(registry.config.identity.root)
    if configured != root:
        raise WorkspaceLifecycleError(
            "workspace registry root does not match the active canonical workspace"
        )


def _assert_not_symlink(path: Path, *, label: str) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise WorkspaceLifecycleError(f"{label} is not readable") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise WorkspaceLifecycleError(f"{label} must not be a symlink")


def _assert_no_symlink_components(path: Path, *, label: str) -> None:
    """Reject a path whose existing lexical components include a symlink.

    ``Path.resolve`` follows links, so checking only its result would allow an
    archive path to escape through a linked parent or linked destination.  Walk
    the lexical path first and stop at the first missing component; later
    components cannot already contain a symlink when that ancestor is absent.
    """
    candidate = path if path.is_absolute() else path.absolute()
    current = Path(candidate.anchor)
    for component in candidate.parts[1:]:
        current /= component
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            break
        except OSError as exc:
            raise WorkspaceLifecycleError(f"{label} is not readable") from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise WorkspaceLifecycleError(f"{label} must not contain symlink components")


def _path_present(path: Path) -> bool:
    """Return lstat-style existence, including dangling symlinks."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise WorkspaceLifecycleError(f"workspace path is not readable: {path.name}") from exc
    return True


def _ensure_directory(path: Path, *, label: str) -> None:
    _assert_not_symlink(path, label=label)
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise WorkspaceLifecycleError(f"{label} cannot be created") from exc
    _assert_not_symlink(path, label=label)
    try:
        if not path.is_dir():
            raise WorkspaceLifecycleError(f"{label} must be a directory")
    except OSError as exc:
        raise WorkspaceLifecycleError(f"{label} is not readable") from exc


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as exc:
        raise WorkspaceLifecycleError(f"cannot sync workspace sidecar: {path.name}") from exc
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _fsync_file(path: Path) -> None:
    try:
        with path.open("rb") as handle:
            os.fsync(handle.fileno())
    except OSError as exc:
        raise WorkspaceLifecycleError(f"cannot sync workspace file: {path.name}") from exc


def _atomic_json_write(path: Path, payload: dict[str, Any]) -> None:
    _ensure_directory(path.parent, label="workspace journal directory")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    encoded = _canonical_json(payload).encode("utf-8")
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise WorkspaceLifecycleError(f"cannot atomically write {path.name}") from exc


def _refresh_journal_digest(journal: dict[str, Any]) -> None:
    """Refresh the journal's corruption-detection checksum in place."""
    body = dict(journal)
    body.pop("journal_sha256", None)
    journal["journal_sha256"] = _digest_json(body)


def _workspace_root_digest(root: Path) -> str:
    """Return a non-reversible binding for the canonical lexical root."""
    return hashlib.sha256(str(root).encode("utf-8")).hexdigest()


_ROOT_IDENTITY_KEYS = frozenset({"path_digest", "device", "inode"})


def _root_identity(root: Path, *, label: str) -> dict[str, int | str]:
    """Capture a directory's lexical, device, and inode identity."""
    try:
        identity = canonical_workspace_root_identity(root)
    except WorkspaceStateError as exc:
        raise WorkspaceLifecycleError(f"{label} identity is unavailable") from exc
    if set(identity) != _ROOT_IDENTITY_KEYS:
        raise WorkspaceLifecycleError(f"{label} identity is incomplete")
    return identity


def _validate_root_identity(value: object, *, label: str) -> dict[str, int | str]:
    if not isinstance(value, dict) or set(value) != _ROOT_IDENTITY_KEYS:
        raise WorkspaceLifecycleError(f"{label} identity is invalid")
    path_digest = value.get("path_digest")
    if not isinstance(path_digest, str) or not _DIGEST_PATTERN.fullmatch(path_digest):
        raise WorkspaceLifecycleError(f"{label} path identity is invalid")
    identity: dict[str, int | str] = {"path_digest": path_digest}
    for field in ("device", "inode"):
        field_value = value.get(field)
        if isinstance(field_value, bool) or not isinstance(field_value, int) or field_value < 0:
            raise WorkspaceLifecycleError(f"{label} {field} identity is invalid")
        identity[field] = field_value
    return identity


def _assert_root_identity(
    root: Path,
    expected: object,
    *,
    label: str,
    check_path_digest: bool = True,
) -> dict[str, int | str]:
    """Fail closed when the canonical root was replaced at the same path."""
    expected_identity = _validate_root_identity(expected, label=label)
    actual_identity = _root_identity(root, label=label)
    if (
        actual_identity["device"] != expected_identity["device"]
        or actual_identity["inode"] != expected_identity["inode"]
        or (
            check_path_digest
            and actual_identity["path_digest"] != expected_identity["path_digest"]
        )
    ):
        raise WorkspaceLifecycleError(f"{label} identity changed")
    return actual_identity


@contextmanager
def _agent_processes_fenced(*, strict: bool):
    """Hold workspace swaps under a launch-blocked, process-free runtime (#1103).

    Process-tool commands see the workspace through binds taken at launch; a
    command still running across a root swap would keep writing into the
    replaced generation.  New launches are refused for the whole operation,
    launches already past the fence are awaited until their leader is
    registered (a window with no wait on the child), and every child is stopped and reaped
    once, before the first rename.  A restore (``strict``) refuses to start
    if that cannot be proven; recovery and rollback are the repair
    primitives, so they log the failure and continue rather than strand a
    half-moved workspace.  Only a process that has launched process tools
    owns any (the module is imported lazily), so maintenance CLIs never
    import the runtime.
    """
    import logging
    import sys

    module = sys.modules.get("src.tools.process_tools")
    if module is None:
        yield
        return
    manager = module.process_runtime_manager
    with manager.launches_blocked():
        receipt = manager.stop_all_processes()
        if receipt.get("unknown") or receipt.get("failed") or receipt.get("conflict"):
            if strict:
                raise WorkspaceLifecycleError("agent processes could not be stopped before the workspace swap")
            logging.getLogger(__name__).warning(
                "Agent processes not proven stopped before a workspace recovery swap: receipt=%s",
                receipt,
            )
        yield


def _agent_process_fence(*, strict: bool):
    def decorate(function):
        @functools.wraps(function)
        def fenced(*args, **kwargs):
            with _agent_processes_fenced(strict=strict):
                return function(*args, **kwargs)

        return fenced

    return decorate


def _replace_root(
    source: Path,
    destination: Path,
    *,
    label: str,
    expected_identity: object | None = None,
    check_path_digest: bool = True,
) -> None:
    """Rename a root after a final identity check immediately before replace."""
    if expected_identity is not None:
        _assert_root_identity(
            source,
            expected_identity,
            label=f"{label} source",
            check_path_digest=check_path_digest,
        )
    _assert_no_symlink_components(source, label=f"{label} source")
    _assert_no_symlink_components(destination, label=f"{label} destination")
    _assert_not_symlink(source, label=f"{label} source")
    _assert_not_symlink(destination, label=f"{label} destination")
    if _path_present(destination):
        raise WorkspaceLifecycleError(f"{label} destination already exists")
    try:
        os.replace(source, destination)
    except OSError as exc:
        raise WorkspaceLifecycleError(f"{label} could not be completed") from exc


def _bounded_identifier_list(value: object, *, label: str) -> None:
    """Allow only short logical identifiers in durable operator receipts."""
    if not isinstance(value, list) or len(value) > MAX_ARCHIVE_MEMBERS:
        raise WorkspaceLifecycleError(f"{label} must be a bounded identifier list")
    for identifier in value:
        if not isinstance(identifier, str) or not identifier or len(identifier) > 256:
            raise WorkspaceLifecycleError(f"{label} contains an invalid identifier")
        if identifier in _SAFE_RECEIPT_SECRET_IDENTIFIERS:
            continue
        if any(ord(character) < 32 or ord(character) == 127 for character in identifier):
            raise WorkspaceLifecycleError(f"{label} contains a control character")
        if _RECEIPT_SECRET_PATTERN.search(identifier):
            raise WorkspaceLifecycleError(f"{label} contains a secret-like identifier")
        if "\\" in identifier:
            raise WorkspaceLifecycleError(f"{label} contains an unsafe identifier")
        normalized = identifier.replace("\\", "/")
        parts = PurePosixPath(normalized).parts
        if (
            normalized.startswith("/")
            or not parts
            or any(part in {"", ".", ".."} for part in parts)
            or normalized != "/".join(parts)
        ):
            raise WorkspaceLifecycleError(f"{label} contains an unsafe identifier")


def _bounded_receipt_count(value: object, *, label: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_ARCHIVE_MEMBERS:
        raise WorkspaceLifecycleError(f"{label} is outside the bounded receipt range")


def _database_row_count(value: object, *, label: str) -> None:
    """A number of database rows, which the archive member limit does not bound."""
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        raise WorkspaceLifecycleError(f"{label} is invalid")


def _validate_stage_receipt(receipt: object) -> dict[str, Any]:
    """Validate the metadata-only receipt shape persisted in a journal.

    A strict allowlist prevents a reconciliation hook from accidentally
    persisting arbitrary provider output, credential material, or free-form
    model text in the recovery record.
    """
    if not isinstance(receipt, dict):
        raise WorkspaceLifecycleError("restore journal stage receipt is missing")
    required = {
        "canonical_entry_count",
        "secret_entry_count",
        "derived_entries_rebuilt",
        "database_verified",
    }
    allowed = required | {"restore_reconciliation"}
    if set(receipt) - allowed or not required.issubset(receipt):
        raise WorkspaceLifecycleError("restore journal stage receipt contains unsupported fields")
    _bounded_receipt_count(receipt["canonical_entry_count"], label="canonical entry count")
    _bounded_receipt_count(receipt["secret_entry_count"], label="secret entry count")
    for field in ("derived_entries_rebuilt", "database_verified"):
        if not isinstance(receipt[field], bool):
            raise WorkspaceLifecycleError(f"restore journal {field} receipt is invalid")

    reconciliation = receipt.get("restore_reconciliation")
    if reconciliation is None:
        return receipt
    if not isinstance(reconciliation, dict):
        raise WorkspaceLifecycleError("restore reconciliation receipt is invalid")
    reconciliation_required = {
        "status",
        "derived_rebuild",
        "authority_invalidation",
        "token_invalidation",
        "secret_values_included",
    }
    if not reconciliation_required.issubset(reconciliation) or set(reconciliation) - reconciliation_required - {"inference_accounting"}:
        raise WorkspaceLifecycleError("restore reconciliation receipt contains unsupported fields")
    if reconciliation["status"] != "ready" or reconciliation["secret_values_included"] is not False:
        raise WorkspaceLifecycleError("restore reconciliation receipt is not secret-safe")

    accounting = reconciliation.get("inference_accounting")
    if accounting is not None:
        if not isinstance(accounting, dict):
            raise WorkspaceLifecycleError("accounting retention receipt is invalid")
        if accounting.get("status") == "not_initialized":
            if set(accounting) != {"status"}:
                raise WorkspaceLifecycleError("accounting retention receipt is invalid")
        elif accounting.get("status") == "retained_latest" and set(accounting) == {"status", "revision", "operations"}:
            for field in ("revision", "operations"):
                if type(accounting[field]) is not int or not 0 <= accounting[field] <= 2**63 - 1:
                    raise WorkspaceLifecycleError("accounting retention count is invalid")
        else:
            raise WorkspaceLifecycleError("accounting retention receipt is invalid")

    derived = reconciliation["derived_rebuild"]
    if not isinstance(derived, dict) or set(derived) != {
        "status",
        "rebuilt_directories",
        "stored_derived_files",
    }:
        raise WorkspaceLifecycleError("derived rebuild receipt is invalid")
    if derived["status"] != "clean_targets_recreated":
        raise WorkspaceLifecycleError("derived rebuild receipt is not ready")
    _bounded_identifier_list(derived["rebuilt_directories"], label="rebuilt directory list")
    _bounded_receipt_count(derived["stored_derived_files"], label="stored derived file count")

    authority = reconciliation["authority_invalidation"]
    required_authority = {
        "status", "tables_present", "operator_sessions_invalidated", "workflow_authority_rows_blocked",
    }
    if not isinstance(authority, dict) or not required_authority.issubset(authority) or set(authority) - required_authority - {
        "continuity_credentials_invalidated", "github_activity_sources_stopped",
    }:
        raise WorkspaceLifecycleError("authority invalidation receipt is invalid")
    _database_row_count(authority.get("continuity_credentials_invalidated", 0), label="invalidated continuity count")
    _database_row_count(authority.get("github_activity_sources_stopped", 0), label="stopped GitHub activity count")
    if authority["status"] != "applied":
        raise WorkspaceLifecycleError("authority invalidation receipt is not applied")
    _bounded_identifier_list(authority["tables_present"], label="authority table list")
    _database_row_count(
        authority["operator_sessions_invalidated"],
        label="invalidated session count",
    )
    _database_row_count(
        authority["workflow_authority_rows_blocked"],
        label="blocked authority count",
    )

    tokens = reconciliation["token_invalidation"]
    if not isinstance(tokens, dict) or set(tokens) != {
        "status",
        "optional_credentials_invalidated",
    }:
        raise WorkspaceLifecycleError("token invalidation receipt is invalid")
    if tokens["status"] != "applied":
        raise WorkspaceLifecycleError("token invalidation receipt is not applied")
    _bounded_identifier_list(
        tokens["optional_credentials_invalidated"],
        label="invalidated credential list",
    )
    return receipt


def _validate_journal(
    journal: object,
    *,
    expected_restore_id: str | None = None,
    expected_workspace_id: str | None = None,
    expected_root_digest: str | None = None,
) -> dict[str, Any]:
    """Validate journal identity and shape before recovery can move roots."""
    if not isinstance(journal, dict):
        raise WorkspaceLifecycleError("restore journal must contain an object")
    if journal.get("journal_version") != JOURNAL_VERSION:
        raise WorkspaceLifecycleError("unsupported restore journal version")

    restore_id = journal.get("restore_id")
    if not isinstance(restore_id, str) or not _RESTORE_ID_PATTERN.fullmatch(restore_id):
        raise WorkspaceLifecycleError("restore journal has an invalid restore_id")
    if expected_restore_id is not None and restore_id != expected_restore_id:
        raise WorkspaceLifecycleError("restore journal identity does not match its record")

    status = journal.get("status")
    if not isinstance(status, str) or status not in _JOURNAL_STATUSES:
        raise WorkspaceLifecycleError("restore journal has an unknown state")

    workspace_id = journal.get("workspace_id")
    if not isinstance(workspace_id, str) or not workspace_id or len(workspace_id) > 128:
        raise WorkspaceLifecycleError("restore journal has an invalid workspace identity")
    if expected_workspace_id is not None and workspace_id != expected_workspace_id:
        raise WorkspaceLifecycleError("restore journal workspace identity does not match target")
    root_digest = journal.get("workspace_root_digest")
    if not isinstance(root_digest, str) or not _DIGEST_PATTERN.fullmatch(root_digest):
        raise WorkspaceLifecycleError("restore journal root identity is invalid")
    if expected_root_digest is not None and root_digest != expected_root_digest:
        raise WorkspaceLifecycleError("restore journal root identity does not match target")
    _validate_root_identity(journal.get("workspace_root_identity"), label="workspace root")
    _validate_root_identity(journal.get("stage_root_identity"), label="restore staging root")
    promoted_identity = journal.get("promoted_root_identity")
    if promoted_identity is not None:
        _validate_root_identity(promoted_identity, label="promoted workspace root")
        if promoted_identity != journal.get("stage_root_identity"):
            raise WorkspaceLifecycleError("promoted workspace root identity does not match staging")
    if journal.get("previous_name") != f"{restore_id}/previous-workspace":
        raise WorkspaceLifecycleError("restore journal previous-root binding is invalid")
    if journal.get("stage_name") != restore_id:
        raise WorkspaceLifecycleError("restore journal staging-root binding is invalid")
    created_at = journal.get("created_at")
    if not isinstance(created_at, str) or not created_at:
        raise WorkspaceLifecycleError("restore journal creation timestamp is missing")
    try:
        parsed_created_at = datetime.fromisoformat(created_at)
    except ValueError as exc:
        raise WorkspaceLifecycleError("restore journal creation timestamp is invalid") from exc
    if parsed_created_at.tzinfo is None:
        raise WorkspaceLifecycleError("restore journal creation timestamp must include timezone")
    archive_digest = journal.get("archive_manifest_sha256")
    if not isinstance(archive_digest, str) or not _DIGEST_PATTERN.fullmatch(archive_digest):
        raise WorkspaceLifecycleError("restore journal archive identity is invalid")
    _validate_stage_receipt(journal.get("stage_receipt"))

    actual_digest = journal.get("journal_sha256")
    digest_body = dict(journal)
    digest_body.pop("journal_sha256", None)
    if not isinstance(actual_digest, str) or not _DIGEST_PATTERN.fullmatch(actual_digest):
        raise WorkspaceLifecycleError("restore journal checksum is missing")
    if _digest_json(digest_body) != actual_digest:
        raise WorkspaceLifecycleError("restore journal checksum mismatch")
    return journal


def _write_journal(path: Path, journal: dict[str, Any]) -> None:
    """Write a validated, self-checksummed journal and update its caller."""
    candidate = dict(journal)
    _refresh_journal_digest(candidate)
    _validate_journal(candidate, expected_restore_id=candidate.get("restore_id"))
    encoded = _canonical_json(candidate).encode("utf-8")
    if len(encoded) > MAX_JOURNAL_BYTES:
        raise WorkspaceLifecycleError("restore journal exceeds bounded size")
    _atomic_json_write(path, candidate)
    journal.clear()
    journal.update(candidate)


def _safe_logical_path(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidWorkspaceArchiveError(f"{field} must be a non-empty logical path")
    normalized = value.replace("\\", "/")
    if "\x00" in normalized or PurePosixPath(normalized).is_absolute():
        raise InvalidWorkspaceArchiveError(f"{field} contains an unsafe absolute path")
    windows_path = PureWindowsPath(normalized)
    if windows_path.is_absolute() or windows_path.drive or normalized.startswith("//"):
        raise InvalidWorkspaceArchiveError(f"{field} contains an unsafe absolute path")
    parts = PurePosixPath(normalized).parts
    if (
        not parts
        or any(part in {"", ".", ".."} for part in parts)
        or any(":" in part for part in parts)
        or normalized != "/".join(parts)
    ):
        raise InvalidWorkspaceArchiveError(f"{field} contains unsafe path traversal")
    return normalized


def _safe_restore_id(restore_id: str | None) -> str:
    value = restore_id or f"restore-{uuid.uuid4().hex}"
    if not isinstance(value, str) or not _RESTORE_ID_PATTERN.fullmatch(value):
        raise WorkspaceLifecycleError("restore_id must be a bounded restore-* slug")
    return value


def _safe_entry_path(root: Path, logical_path: str, registry: WorkspaceStateRegistry) -> Path:
    normalized = _safe_logical_path(logical_path, field="workspace path")
    registry.classify_path(normalized)
    candidate = root.joinpath(*PurePosixPath(normalized).parts)
    current = root
    for component in PurePosixPath(normalized).parts:
        current /= component
        _assert_not_symlink(current, label=f"workspace path {normalized}")
    try:
        resolved_root = root.resolve(strict=False)
        candidate.resolve(strict=False).relative_to(resolved_root)
    except (OSError, ValueError) as exc:
        raise WorkspaceLifecycleError(f"workspace path escapes root: {normalized}") from exc
    return candidate


def _regular_file_bytes(
    path: Path,
    *,
    label: str,
    max_bytes: int | None = None,
) -> bytes:
    _assert_not_symlink(path, label=label)
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
        )
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            os.close(descriptor)
            raise WorkspaceLifecycleError(f"{label} must be a regular file")
        with os.fdopen(descriptor, "rb") as handle:
            if max_bytes is not None and metadata.st_size > max_bytes:
                raise WorkspaceLifecycleError(f"{label} exceeds bounded size")
            payload = handle.read(max_bytes + 1 if max_bytes is not None else -1)
            if max_bytes is not None and len(payload) > max_bytes:
                raise WorkspaceLifecycleError(f"{label} exceeds bounded size")
            return payload
    except OSError as exc:
        raise WorkspaceLifecycleError(f"{label} is not readable") from exc


def _manifest_entries(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise InvalidWorkspaceArchiveError("workspace manifest entries are missing")
    entries: dict[str, dict[str, Any]] = {}
    for raw in raw_entries:
        if not isinstance(raw, dict):
            raise InvalidWorkspaceArchiveError("workspace manifest entry is not an object")
        logical_path = _safe_logical_path(raw.get("logical_path"), field="manifest logical_path")
        if logical_path in entries:
            raise InvalidWorkspaceArchiveError(f"duplicate manifest path: {logical_path}")
        if "required" in raw and not isinstance(raw["required"], bool):
            raise InvalidWorkspaceArchiveError(f"manifest requiredness is invalid: {logical_path}")
        entries[logical_path] = raw
    return entries


def _assert_archivable_names(manifest: dict[str, Any]) -> None:
    """Refuse at backup what ``_load_archive`` would refuse at restore (#1138)."""
    archived: dict[str, str] = {}
    for entry in manifest["entries"]:
        logical_path = entry["logical_path"]
        try:
            unchanged = _safe_logical_path(logical_path, field="workspace path") == logical_path
        except InvalidWorkspaceArchiveError:
            unchanged = False
        if not unchanged:
            raise UnarchivableNameError(logical_path, "workspace name cannot be archived")
        if entry.get("file_type") == "directory" or entry.get("state_class") not in _ARCHIVEABLE_STATE_CLASSES:
            continue
        if archived.setdefault(logical_path.casefold(), logical_path) != logical_path:
            raise UnarchivableNameError(logical_path, "workspace names differ only by case")


def _required_canonical_paths(registry: WorkspaceStateRegistry) -> set[str]:
    return {
        spec.logical_path
        for spec in registry.config.declared_paths
        if spec.required and spec.state_class is WorkspaceStateClass.CANONICAL
    }


def _assert_required_canonical_paths(
    entries: dict[str, dict[str, Any]],
    registry: WorkspaceStateRegistry,
    *,
    error_type: type[WorkspaceLifecycleError] = WorkspaceLifecycleError,
) -> None:
    """Require every declared required canonical root in a source manifest."""
    missing = sorted(_required_canonical_paths(registry) - set(entries))
    if missing:
        raise error_type(
            "workspace manifest is incomplete; missing required canonical paths: "
            + ", ".join(missing)
        )


def _owner_lock_path(root: Path) -> Path:
    return root / _OWNER_LOCK_LOGICAL_PATH


def _ensure_owner_lock_handoff(
    source_root: Path,
    destination_root: Path,
    registry: WorkspaceStateRegistry,
) -> None:
    """Carry the owner-lock inode into the next root generation.

    Production ownership is bound to the lock inode inside the bind.  A hard
    link is installed before a root rename so the descriptor already held by
    the maintenance fence remains the descriptor used by the promoted root.
    """
    if registry.config.identity.root_kind is not WorkspaceRootKind.PRODUCTION:
        return
    source_lock = _owner_lock_path(source_root)
    destination_lock = _owner_lock_path(destination_root)
    _assert_no_symlink_components(source_lock, label="production owner lock source")
    _assert_no_symlink_components(destination_lock, label="production owner lock destination")
    try:
        source_metadata = source_lock.lstat()
    except OSError as exc:
        raise WorkspaceLifecycleError("production owner lock source is unavailable") from exc
    if not stat.S_ISREG(source_metadata.st_mode):
        raise WorkspaceLifecycleError("production owner lock source must be a regular file")
    try:
        destination_metadata = destination_lock.lstat()
    except FileNotFoundError:
        destination_metadata = None
    except OSError as exc:
        raise WorkspaceLifecycleError("production owner lock destination is unreadable") from exc
    if destination_metadata is not None:
        if stat.S_ISLNK(destination_metadata.st_mode) or not stat.S_ISREG(destination_metadata.st_mode):
            raise WorkspaceLifecycleError("production owner lock destination is unsafe")
        if (
            destination_metadata.st_dev == source_metadata.st_dev
            and destination_metadata.st_ino == source_metadata.st_ino
        ):
            return

    # The declared staging name, so one left by a crash never blocks a backup. The
    # fence is held, so a file of that name can only be such a leftover.
    temporary = destination_lock.with_name(f".{destination_lock.name}.{os.getpid()}.tmp")
    try:
        temporary.unlink(missing_ok=True)
        os.link(source_lock, temporary, follow_symlinks=False)
        os.replace(temporary, destination_lock)
        _fsync_directory(destination_root)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise WorkspaceLifecycleError("production owner lock handoff could not be completed") from exc
    try:
        linked_metadata = destination_lock.lstat()
    except OSError as exc:
        raise WorkspaceLifecycleError("production owner lock handoff cannot be verified") from exc
    if (
        linked_metadata.st_dev != source_metadata.st_dev
        or linked_metadata.st_ino != source_metadata.st_ino
    ):
        raise WorkspaceLifecycleError("production owner lock handoff identity mismatch")


def _archive_manifest(
    source_manifest: dict[str, Any],
    registry: WorkspaceStateRegistry,
) -> dict[str, Any]:
    source_entries = _manifest_entries(source_manifest)
    archive_entries: list[dict[str, Any]] = []
    for logical_path in sorted(source_entries):
        source_entry = source_entries[logical_path]
        try:
            state_class = registry.classify_path(logical_path).value
        except WorkspaceStateError as exc:
            raise WorkspaceLifecycleError(f"manifest path is not registry-owned: {logical_path}") from exc
        if source_entry.get("state_class") != state_class:
            raise WorkspaceLifecycleError(f"manifest state classification drift: {logical_path}")
        file_type = source_entry.get("file_type")
        if state_class in _SECRET_STATE_CLASSES and file_type != "file":
            raise WorkspaceLifecycleError(f"secret material must be a regular file: {logical_path}")
        archived = bool(
            file_type in {"file", "sqlite"}
            and state_class in _ARCHIVEABLE_STATE_CLASSES
        )
        if state_class in _SECRET_STATE_CLASSES and archived:
            raise WorkspaceLifecycleError(f"secret material cannot be archived: {logical_path}")
        archive_entries.append(
            {
                "logical_path": logical_path,
                "state_class": state_class,
                "file_type": str(file_type or ""),
                "mode": int(source_entry.get("mode", 0)),
                "size_bytes": int(source_entry.get("size_bytes", 0)),
                "sha256": str(source_entry.get("sha256", "")),
                "digest_scope": str(source_entry.get("digest_scope", "")),
                "required": bool(source_entry.get("required", True)),
                # Registry SQLite digests intentionally cover only redacted
                # metadata.  The archive needs an independent payload digest
                # so its bytes can still be checked without exposing them in
                # the source inventory contract.
                "payload_sha256": None,
                "archived": archived,
                "excluded_reason": None if archived else (
                    "secret_metadata_only"
                    if state_class in _SECRET_STATE_CLASSES
                    else "rebuild_or_disposable"
                ),
            }
        )
    body = {
        "archive_format": ARCHIVE_FORMAT,
        "archive_version": ARCHIVE_VERSION,
        "workspace_id": source_manifest.get("workspace_id"),
        "workspace_version": source_manifest.get("workspace_version"),
        "source_manifest_sha256": source_manifest.get("manifest_sha256"),
        "workspace_manifest": source_manifest,
        "archive_entries": archive_entries,
        # Carry the explicit M6 schema contract through the archive envelope;
        # the SQLite payload remains the canonical source of binding rows.
        "database_operator_contracts": (
            dict(
                source_manifest.get("database", {}).get("operator_contracts", {})
            )
            if isinstance(source_manifest.get("database"), dict)
            and isinstance(source_manifest.get("database", {}).get("operator_contracts"), dict)
            else {
                "work_board_routine_binding": work_board_routine_binding_contract(
                    present=any(
                        item.get("name") == WORK_BOARD_ROUTINE_BINDING_TABLE
                        for item in source_manifest.get("database", {}).get("tables", [])
                        if isinstance(item, dict)
                    )
                ),
                "work_board_input_artifact": work_board_input_artifact_contract(
                    present=any(
                        item.get("name") == WORK_BOARD_INPUT_ARTIFACT_TABLE
                        for item in source_manifest.get("database", {}).get("tables", [])
                        if isinstance(item, dict)
                    )
                ),
            }
        ),
    }
    body["manifest_sha256"] = _digest_json(body)
    return body


def _archive_path(root: Path, archive_path: str | os.PathLike[str] | None) -> Path:
    backup_root = workspace_backup_dir(root)
    if archive_path is None:
        return backup_root / f"backup-{uuid.uuid4().hex}.seraph.zip"
    candidate = Path(archive_path).expanduser()
    if not candidate.is_absolute():
        candidate = backup_root / candidate
    # Keep the lexical path for the eventual write.  Resolving first would
    # follow a symlinked destination/parent and make the safety check observe a
    # different path than the one opened by ZipFile.
    candidate = candidate.absolute()
    _assert_no_symlink_components(candidate, label="backup archive path")
    resolved_candidate = candidate.resolve(strict=False)
    if resolved_candidate == root or root in resolved_candidate.parents:
        raise WorkspaceLifecycleError("backup archive must not be stored inside active workspace")
    _assert_not_symlink(candidate.parent, label="backup archive parent")
    return candidate


def _zip_info(name: str, mode: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_STORED
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | (mode & 0o7777)) << 16
    return info


def _fold_database_log(root: Path, registry: WorkspaceStateRegistry) -> None:
    """Fold committed SQLite transactions into the database file before it is copied.

    A killed backend leaves them in ``<database>-wal``, which is never archived,
    so a copy of the database file alone would silently miss them (#1138). The
    caller holds the maintenance fence. An unfinished fold refuses the backup.
    """
    name = registry.config.database_path
    if not name:
        return
    database = _safe_entry_path(root, name, registry)
    log = database.with_name(database.name + "-wal")
    if not database.is_file() or any(path.is_symlink() for path in (database, log)):
        return  # the inventory below reports a missing or unsafe database itself
    try:
        connection = sqlite3.connect(f"file:{quote(str(database), safe='/')}?mode=rw", uri=True)
        try:
            row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            connection.close()
        complete = row is not None and row[0] == 0 and (not log.exists() or log.stat().st_size == 0)
    except (OSError, sqlite3.Error) as exc:
        raise WorkspaceLifecycleError("workspace database log could not be folded before backup") from exc
    if not complete:
        raise WorkspaceLifecycleError("workspace database is in use; its log could not be folded before backup")


def _absent_first_use_paths(root: Path, entries: dict[str, dict[str, Any]], registry: WorkspaceStateRegistry) -> list[str]:
    """Optional canonical state this backup does not hold, so the receipt shows it.

    Model settings are optional only until inference was set up: after that a
    restore without them is refused, so a backup without them is refused too.
    So are settings that cannot be read, whose consent no restore could revoke.
    """
    absent = sorted(spec.logical_path for spec in registry.config.declared_paths
                    if not spec.required and spec.state_class is WorkspaceStateClass.CANONICAL
                    and spec.logical_path not in entries)
    if registry.config.identity.root_kind is WorkspaceRootKind.PRODUCTION and "model-fabric-settings.json" in absent:
        from src.workspace.production import ProductionWorkspace, read_lifecycle_receipt
        receipt = read_lifecycle_receipt(ProductionWorkspace(host_root=root)) or {}
        if (receipt.get("provider_policy") or {}).get("revision", 0):
            raise WorkspaceLifecycleError("model settings are missing although inference was set up")
    elif registry.config.identity.root_kind is WorkspaceRootKind.PRODUCTION and "model-fabric-settings.json" in entries:
        from src.workspace.accounting_witness import MODEL_SETTINGS_UNREADABLE, restorable_policy
        if not restorable_policy((root / "model-fabric-settings.json").read_bytes()):
            raise WorkspaceLifecycleError(MODEL_SETTINGS_UNREADABLE)
    return absent


def backup_workspace(
    root: str | os.PathLike[str],
    *,
    registry: WorkspaceStateRegistry,
    archive_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Create an atomic, versioned archive from the registry inventory."""
    resolved_root = canonical_workspace_root(root)
    _registry_root(resolved_root, registry)
    _require_production_fence(registry)
    root_identity = _root_identity(resolved_root, label="active workspace root")
    _fold_database_log(resolved_root, registry)
    source_manifest = registry.build_manifest()
    _assert_archivable_names(source_manifest)
    source_entries = _manifest_entries(source_manifest)
    _assert_required_canonical_paths(source_entries, registry)
    absent_paths = _absent_first_use_paths(resolved_root, source_entries, registry)
    _assert_root_identity(
        resolved_root,
        root_identity,
        label="active workspace root before backup",
    )
    archive_manifest = _archive_manifest(source_manifest, registry)
    destination = _archive_path(resolved_root, archive_path)
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    archive_entries = {
        item["logical_path"]: item
        for item in archive_manifest["archive_entries"]
        if item["archived"]
    }
    archived_bytes = 0
    archive_total_limit = min(
        MAX_ARCHIVE_UNCOMPRESSED_BYTES,
        registry.config.max_total_bytes,
    )
    payloads: dict[str, bytes] = {}
    try:
        for logical_path in sorted(archive_entries):
            _assert_root_identity(
                resolved_root,
                root_identity,
                label="active workspace root during backup",
            )
            entry = archive_entries[logical_path]
            source_path = _safe_entry_path(resolved_root, logical_path, registry)
            payload = _regular_file_bytes(source_path, label=f"workspace file {logical_path}")
            expected = source_entries[logical_path]
            if len(payload) != int(expected.get("size_bytes", -1)):
                raise WorkspaceLifecycleError(f"workspace changed during backup: {logical_path}")
            digest_scope = expected.get("digest_scope")
            if digest_scope == "content":
                if _sha256_bytes(payload) != expected.get("sha256"):
                    raise WorkspaceLifecycleError(f"workspace changed during backup: {logical_path}")
            elif digest_scope == "redacted_metadata" and logical_path == registry.config.database_path:
                expected_database = source_manifest.get("database")
                if isinstance(expected_database, dict):
                    actual_database = registry._sqlite_inventory(source_path)  # type: ignore[attr-defined]
                    for field in ("schema_fingerprint", "table_count", "row_count", "schema_object_count"):
                        if actual_database.get(field) != expected_database.get(field):
                            raise WorkspaceLifecycleError(f"workspace changed during backup: {logical_path}")
            elif digest_scope != "redacted_metadata":
                raise WorkspaceLifecycleError(f"unsupported workspace digest scope: {logical_path}")
            archived_bytes += len(payload)
            if archived_bytes > archive_total_limit:
                raise WorkspaceLifecycleError(
                    "archive uncompressed payload exceeds bounded total size"
                )
            entry["payload_sha256"] = _sha256_bytes(payload)
            payloads[logical_path] = payload
        _refresh_manifest_digest(archive_manifest)
        _ensure_directory(destination.parent, label="backup archive directory")
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED) as archive:
            archive.writestr(_zip_info(MANIFEST_MEMBER, 0o600), _canonical_json(archive_manifest).encode("utf-8"))
            for logical_path in sorted(archive_entries):
                entry = archive_entries[logical_path]
                archive.writestr(
                    _zip_info(f"{PAYLOAD_PREFIX}{logical_path}", int(entry["mode"])),
                    payloads[logical_path],
                )
        _fsync_file(temporary)
        payloads.clear()
        _load_archive(temporary, registry)  # only an archive that a restore accepts is published
        _assert_root_identity(
            resolved_root,
            root_identity,
            label="active workspace root before backup publish",
        )
        os.replace(temporary, destination)
        _fsync_directory(destination.parent)
    except WorkspaceLifecycleError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, WorkspaceLifecycleError):
            raise
        raise WorkspaceLifecycleError("workspace backup archive could not be written") from exc
    return {
        "status": "created",
        "archive_format": ARCHIVE_FORMAT,
        "archive_version": ARCHIVE_VERSION,
        "archive_path": str(destination),
        "archive_manifest_sha256": archive_manifest["manifest_sha256"],
        "source_manifest_sha256": source_manifest["manifest_sha256"],
        "member_count": len(archive_entries),
        "size_bytes": destination.stat().st_size,
        "secret_values_included": False,
        "derived_state_included": False,
        "absent_optional_paths": absent_paths,
    }


def _read_json_member(archive: zipfile.ZipFile, name: str) -> dict[str, Any]:
    try:
        info = archive.getinfo(name)
        if info.file_size < 0 or info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
            raise InvalidWorkspaceArchiveError("archive member exceeds bounded size")
        raw = archive.read(info)
        value = json.loads(raw.decode("utf-8"))
    except InvalidWorkspaceArchiveError:
        raise
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
        raise InvalidWorkspaceArchiveError(f"archive {name} is missing or invalid") from exc
    if not isinstance(value, dict):
        raise InvalidWorkspaceArchiveError(f"archive {name} must contain an object")
    return value


def _validate_zip_member(info: zipfile.ZipInfo, *, expected_prefix: str | None = None) -> str:
    name = info.filename
    if not isinstance(name, str) or not name or "\\" in name:
        raise InvalidWorkspaceArchiveError("archive member has an unsafe name")
    if info.is_dir() or name.startswith("/"):
        raise InvalidWorkspaceArchiveError("archive directories are not supported as members")
    mode = (info.external_attr >> 16) & 0o170000
    if mode == stat.S_IFLNK:
        raise InvalidWorkspaceArchiveError("archive symlink members are not allowed")
    if mode not in {0, stat.S_IFREG}:
        raise InvalidWorkspaceArchiveError("archive special-file members are not allowed")
    if expected_prefix is not None and not name.startswith(expected_prefix):
        raise InvalidWorkspaceArchiveError("archive contains an unexpected member")
    return name


def _load_archive(
    archive_path: Path,
    registry: WorkspaceStateRegistry,
) -> _LoadedArchive:
    try:
        _assert_no_symlink_components(archive_path, label="workspace backup archive path")
        _assert_not_symlink(archive_path, label="workspace backup archive")
    except WorkspaceLifecycleError as exc:
        raise InvalidWorkspaceArchiveError("workspace backup archive must not be a symlink") from exc
    try:
        archive_metadata = archive_path.stat()
    except OSError as exc:
        raise InvalidWorkspaceArchiveError("workspace backup archive is missing") from exc
    if not archive_path.is_file() or not stat.S_ISREG(archive_metadata.st_mode):
        raise InvalidWorkspaceArchiveError("workspace backup archive is missing")
    if archive_metadata.st_size > MAX_ARCHIVE_BYTES:
        raise InvalidWorkspaceArchiveError("workspace backup archive exceeds bounded size")
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ARCHIVE_MEMBERS:
                raise InvalidWorkspaceArchiveError("workspace backup archive has too many members")
            names = [_validate_zip_member(info) for info in infos]
            if len(names) != len(set(names)):
                raise InvalidWorkspaceArchiveError("archive contains duplicate members")
            folded_names = [name.casefold() for name in names]
            if len(folded_names) != len(set(folded_names)):
                raise InvalidWorkspaceArchiveError("archive contains case-colliding members")
            if names.count(MANIFEST_MEMBER) != 1:
                raise InvalidWorkspaceArchiveError("archive must contain exactly one manifest.json")
            manifest = _read_json_member(archive, MANIFEST_MEMBER)
            digest_body = dict(manifest)
            actual_digest = digest_body.pop("manifest_sha256", None)
            if not isinstance(actual_digest, str) or _digest_json(digest_body) != actual_digest:
                raise InvalidWorkspaceArchiveError("archive manifest checksum mismatch")
            if manifest.get("archive_format") != ARCHIVE_FORMAT or manifest.get("archive_version") != ARCHIVE_VERSION:
                raise InvalidWorkspaceArchiveError("unsupported workspace archive version")
            source_manifest = manifest.get("workspace_manifest")
            if not isinstance(source_manifest, dict):
                raise InvalidWorkspaceArchiveError("archive workspace manifest is missing")
            _validate_manifest_digest(source_manifest, label="source workspace manifest")
            if source_manifest.get("manifest_sha256") != manifest.get("source_manifest_sha256"):
                raise InvalidWorkspaceArchiveError("source workspace manifest checksum mismatch")
            if (
                manifest.get("workspace_id") != source_manifest.get("workspace_id")
                or manifest.get("workspace_version") != source_manifest.get("workspace_version")
            ):
                raise InvalidWorkspaceArchiveError("archive workspace identity metadata mismatch")
            if source_manifest.get("workspace_id") != registry.config.identity.workspace_id:
                raise InvalidWorkspaceArchiveError("archive workspace identity does not match target")
            if source_manifest.get("workspace_version") != registry.config.workspace_version:
                raise InvalidWorkspaceArchiveError("archive workspace version does not match target")
            if source_manifest.get("root_kind") != registry.config.identity.root_kind.value:
                raise InvalidWorkspaceArchiveError("archive workspace root kind does not match target")
            archive_contracts = manifest.get("database_operator_contracts")
            source_database = source_manifest.get("database")
            source_contracts = (
                source_database.get("operator_contracts")
                if isinstance(source_database, dict)
                else None
            )
            if (
                archive_contracts is not None
                and source_contracts is not None
                and archive_contracts != source_contracts
            ):
                raise InvalidWorkspaceArchiveError(
                    "archive database operator contract does not match source manifest"
                )
            source_entries = _manifest_entries(source_manifest)
            if len(source_entries) > registry.config.max_entries:
                raise InvalidWorkspaceArchiveError("archive source manifest has too many entries")
            _assert_required_canonical_paths(
                source_entries,
                registry,
                error_type=InvalidWorkspaceArchiveError,
            )
            archive_entries = manifest.get("archive_entries")
            if not isinstance(archive_entries, list):
                raise InvalidWorkspaceArchiveError("archive entry index is missing")
            if len(archive_entries) > registry.config.max_entries:
                raise InvalidWorkspaceArchiveError("archive entry index has too many entries")
            indexed: dict[str, dict[str, Any]] = {}
            archived_bytes = 0
            archive_total_limit = min(
                MAX_ARCHIVE_UNCOMPRESSED_BYTES,
                registry.config.max_total_bytes,
            )
            for raw in archive_entries:
                if not isinstance(raw, dict):
                    raise InvalidWorkspaceArchiveError("archive entry index is invalid")
                logical_path = _safe_logical_path(raw.get("logical_path"), field="archive logical_path")
                if logical_path in indexed or logical_path not in source_entries:
                    raise InvalidWorkspaceArchiveError(f"archive entry is duplicate or unknown: {logical_path}")
                indexed[logical_path] = raw
                if not isinstance(raw.get("archived"), bool):
                    raise InvalidWorkspaceArchiveError(f"archive entry flag is invalid: {logical_path}")
                source_entry = source_entries[logical_path]
                try:
                    path_spec = registry.path_spec(logical_path)
                    state_class = path_spec.state_class.value
                except WorkspaceStateError as exc:
                    raise InvalidWorkspaceArchiveError(
                        f"archive path is not registry-owned: {logical_path}"
                    ) from exc
                if raw.get("state_class") != state_class or source_entry.get("state_class") != state_class:
                    raise InvalidWorkspaceArchiveError(f"archive state classification drift: {logical_path}")
                if state_class in _SECRET_STATE_CLASSES and source_entry.get("file_type") != "file":
                    raise InvalidWorkspaceArchiveError(f"secret material must be a regular file: {logical_path}")
                expected_archived = bool(
                    source_entry.get("file_type") in {"file", "sqlite"}
                    and state_class in _ARCHIVEABLE_STATE_CLASSES
                )
                if raw.get("archived") != expected_archived:
                    raise InvalidWorkspaceArchiveError(f"archive inclusion drift: {logical_path}")
                for field in ("file_type", "mode", "size_bytes", "sha256", "digest_scope"):
                    if raw.get(field) != source_entry.get(field):
                        raise InvalidWorkspaceArchiveError(f"archive metadata drift: {logical_path}")
                source_size = source_entry.get("size_bytes")
                raw_size = raw.get("size_bytes")
                if (
                    isinstance(source_size, bool)
                    or not isinstance(source_size, int)
                    or source_size < 0
                    or isinstance(raw_size, bool)
                    or not isinstance(raw_size, int)
                    or raw_size != source_size
                    or source_size > registry.config.max_file_bytes
                ):
                    raise InvalidWorkspaceArchiveError(f"archive size metadata is invalid: {logical_path}")
                if raw.get("archived"):
                    archived_bytes += source_size
                    if archived_bytes > archive_total_limit:
                        raise InvalidWorkspaceArchiveError(
                            "archive uncompressed payload exceeds bounded total size"
                        )
                source_has_required = "required" in source_entry
                raw_has_required = "required" in raw
                source_required = source_entry.get("required", path_spec.required)
                raw_required = raw.get("required", path_spec.required)
                if source_has_required and not isinstance(source_required, bool):
                    raise InvalidWorkspaceArchiveError(f"source requiredness is invalid: {logical_path}")
                if raw_has_required and not isinstance(raw_required, bool):
                    raise InvalidWorkspaceArchiveError(f"archive requiredness is invalid: {logical_path}")
                if source_has_required != raw_has_required:
                    raise InvalidWorkspaceArchiveError(f"archive requiredness drift: {logical_path}")
                # Archives made before #1138 record first-use canonical paths as
                # required. The entry is present, so the stricter record is met;
                # every other difference, and any downgrade, is still drift.
                formerly_required = (source_required is True and not path_spec.required
                                     and state_class in _ARCHIVEABLE_STATE_CLASSES)
                if source_required != raw_required or (source_required != path_spec.required and not formerly_required):
                    raise InvalidWorkspaceArchiveError(f"current requiredness drift: {logical_path}")
                if raw.get("archived") and not isinstance(raw.get("payload_sha256"), str):
                    raise InvalidWorkspaceArchiveError(f"archive payload digest is missing: {logical_path}")
                if not raw.get("archived") and raw.get("payload_sha256") is not None:
                    raise InvalidWorkspaceArchiveError(f"excluded archive entry has payload: {logical_path}")
                if state_class in _SECRET_STATE_CLASSES and raw.get("archived"):
                    raise InvalidWorkspaceArchiveError("archive contains secret material")
            if set(indexed) != set(source_entries):
                raise InvalidWorkspaceArchiveError("archive entry index does not cover the source manifest")
            current_required_secrets = {
                spec.logical_path
                for spec in registry.config.declared_paths
                if secret_file_required(spec) and spec.state_class in _SECRET_STATE_CLASSES
            }
            missing_required_secrets = sorted(current_required_secrets - set(source_entries))
            if missing_required_secrets:
                raise InvalidWorkspaceArchiveError(
                    "archive is missing required secret material metadata: "
                    + ", ".join(missing_required_secrets)
                )
            payloads: dict[str, bytes] = {}
            expected_payload_members = {
                f"{PAYLOAD_PREFIX}{logical_path}"
                for logical_path, entry in indexed.items()
                if entry.get("archived")
            }
            actual_payload_members: set[str] = set()
            for name in names:
                if name.startswith(PAYLOAD_PREFIX):
                    _safe_logical_path(name[len(PAYLOAD_PREFIX):], field="archive payload path")
                    actual_payload_members.add(name)
            if actual_payload_members != expected_payload_members:
                raise InvalidWorkspaceArchiveError("archive payload members do not match manifest")
            for info in infos:
                name = info.filename
                if name == MANIFEST_MEMBER:
                    continue
                _validate_zip_member(info, expected_prefix=PAYLOAD_PREFIX)
                logical_path = name[len(PAYLOAD_PREFIX):]
                logical_path = _safe_logical_path(logical_path, field="archive payload path")
                if info.file_size < 0 or info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
                    raise InvalidWorkspaceArchiveError("archive member exceeds bounded size")
                entry = indexed[logical_path]
                expected_size = entry.get("size_bytes")
                if not isinstance(expected_size, int) or isinstance(expected_size, bool):
                    raise InvalidWorkspaceArchiveError(f"archive size metadata is invalid: {logical_path}")
                if info.file_size != expected_size:
                    raise InvalidWorkspaceArchiveError(f"archive payload size mismatch: {logical_path}")
                payload = archive.read(info)
                if len(payload) > MAX_ARCHIVE_MEMBER_BYTES:
                    raise InvalidWorkspaceArchiveError("archive member exceeds bounded size")
                payload_digest = entry.get("payload_sha256")
                if not isinstance(payload_digest, str):
                    raise InvalidWorkspaceArchiveError(f"archive payload digest is missing: {logical_path}")
                if len(payload) != int(entry.get("size_bytes", -1)) or _sha256_bytes(payload) != payload_digest:
                    raise InvalidWorkspaceArchiveError(f"archive payload checksum mismatch: {logical_path}")
                if entry.get("digest_scope") == "content" and _sha256_bytes(payload) != entry.get("sha256"):
                    raise InvalidWorkspaceArchiveError(f"archive payload checksum mismatch: {logical_path}")
                payloads[logical_path] = payload
            return _LoadedArchive(archive_path, manifest, payloads)
    except InvalidWorkspaceArchiveError:
        raise
    except (OSError, TypeError, ValueError, OverflowError, zipfile.BadZipFile, KeyError) as exc:
        raise InvalidWorkspaceArchiveError("workspace backup archive is corrupt or unreadable") from exc


def _write_regular(path: Path, payload: bytes, mode: int) -> None:
    _assert_not_symlink(path, label=f"staged workspace path {path.name}")
    _ensure_directory(path.parent, label="restore staging directory")
    # Without the target's name, which may already be as long as a name can be (#1138).
    temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            mode & 0o7777 or 0o600,
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode & 0o7777 or 0o600)
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise WorkspaceLifecycleError(f"cannot materialize staged file {path.name}") from exc


def _copy_secret(source: Path, destination: Path, mode: int) -> None:
    payload = _regular_file_bytes(source, label="active secret material")
    _write_regular(destination, payload, mode)


def _remove_tree(path: Path, *, label: str) -> None:
    _assert_not_symlink(path, label=label)
    if not path.exists():
        return
    if not path.is_dir():
        raise WorkspaceLifecycleError(f"{label} must be a directory")
    try:
        # A read-only directory of the workspace would keep its own files (#1138).
        for current, directories, _files in os.walk(path, topdown=True, followlinks=False):
            for name in directories:
                directory = Path(current, name)
                mode = directory.lstat().st_mode
                if stat.S_ISDIR(mode) and mode & 0o700 != 0o700:
                    os.chmod(directory, stat.S_IMODE(mode) | 0o700)
        shutil.rmtree(path)
    except OSError as exc:
        raise WorkspaceLifecycleError(f"cannot remove {label}") from exc


def _is_empty_directory(path: Path, *, label: str) -> bool:
    """Return whether an existing sidecar is an empty, safe directory."""
    if not _path_present(path):
        return True
    _assert_no_symlink_components(path, label=label)
    _assert_not_symlink(path, label=label)
    if not path.is_dir():
        raise WorkspaceLifecycleError(f"{label} must be a directory")
    try:
        next(path.iterdir())
    except StopIteration:
        return True
    except OSError as exc:
        raise WorkspaceLifecycleError(f"{label} is not readable") from exc
    return False


def _materialize_stage(
    *,
    root: Path,
    stage: Path,
    loaded: _LoadedArchive,
    registry: WorkspaceStateRegistry,
) -> dict[str, Any]:
    source_manifest = loaded.manifest["workspace_manifest"]
    entries = _manifest_entries(source_manifest)
    _ensure_directory(stage, label="restore staging root")
    directory_modes: list[tuple[Path, int]] = []
    for logical_path in sorted(entries):
        if reset_on_restore(logical_path):
            continue
        entry = entries[logical_path]
        state_class = str(entry.get("state_class"))
        file_type = str(entry.get("file_type"))
        if state_class in _SECRET_STATE_CLASSES and file_type != "file":
            raise InvalidWorkspaceArchiveError(f"secret material must be a regular file: {logical_path}")
        target = _safe_entry_path(stage, logical_path, registry)
        if file_type == "directory":
            _ensure_directory(target, label=f"staged directory {logical_path}")
            directory_modes.append((target, int(entry.get("mode", 0)) & 0o7777))
            continue
        if state_class in _ARCHIVEABLE_STATE_CLASSES:
            payload = loaded.payloads.get(logical_path)
            if payload is None:
                raise InvalidWorkspaceArchiveError(f"canonical payload is missing: {logical_path}")
            _write_regular(target, payload, int(entry.get("mode", 0)))
            continue
        if state_class in _SECRET_STATE_CLASSES:
            source = _safe_entry_path(root, logical_path, registry)
            if not source.is_file() or source.is_symlink():
                if not secret_file_required(registry.path_spec(logical_path)):
                    continue
                raise MissingSecretMaterialError(
                    f"active secret material is missing: {logical_path}"
                )
            _copy_secret(source, target, int(source.stat().st_mode) & 0o7777)
            continue
        # Derived/cache/disposable regular files are intentionally omitted.

    if registry.config.identity.root_kind is WorkspaceRootKind.PRODUCTION and VAULT_KEY_PATH not in entries:
        # The archive is from an install with a configured key; a key file made since is kept.
        key_file = _safe_entry_path(root, VAULT_KEY_PATH, registry)
        if key_file.is_file() and not key_file.is_symlink():
            _copy_secret(key_file, _safe_entry_path(stage, VAULT_KEY_PATH, registry),
                         int(key_file.stat().st_mode) & 0o7777)
    marker = registry.config.identity.synthetic_marker
    if registry.config.identity.root_kind is WorkspaceRootKind.SYNTHETIC_FIXTURE:
        marker_path = _safe_entry_path(stage, marker, registry)
        marker_mode = int(entries.get(marker, {}).get("mode", 0o600)) & 0o7777
        _write_regular(marker_path, SYNTHETIC_MARKER_BYTES, marker_mode)
    _ensure_owner_lock_handoff(root, stage, registry)
    # Last and innermost first, so a read-only directory can be filled (#1138).
    for target, mode in reversed(directory_modes):
        try:
            os.chmod(target, mode)
        except OSError as exc:
            raise WorkspaceLifecycleError(f"cannot set staged directory mode: {target.name}") from exc
    for current, _dirs, _files in os.walk(stage, topdown=False, followlinks=False):
        _fsync_directory(Path(current))
    return _validate_stage(stage, loaded, registry)


def _sqlite_receipt(path: Path, registry: WorkspaceStateRegistry) -> dict[str, Any]:
    try:
        return registry._sqlite_inventory(path)  # type: ignore[attr-defined]
    except (OSError, sqlite3.Error, WorkspaceStateError) as exc:
        raise WorkspaceLifecycleError("staged SQLite database is not readable") from exc


def _assert_reconciled_database(expected: dict[str, Any], actual: dict[str, Any]) -> None:
    """Compare the staged database with the archived one after reconciliation (#1138).

    The unreconciled stage matched the archive exactly. Since then only
    ``retain_inference_accounting`` adds rows or schema: the current ledger
    replaces the archived one (its tables may be new or gain columns), and jobs
    the ledger refers to are added. Every other table keeps its schema and row count.
    """
    before, after = (
        {item["name"]: item for item in receipt.get("tables", [])} for receipt in (expected, actual)
    )
    created = set(after) - set(before)
    if set(before) - set(after) or created - _RETAINED_LEDGER_TABLES:
        raise WorkspaceLifecycleError("staged database table_count mismatch")
    if actual.get("schema_object_count") != int(expected.get("schema_object_count", -1)) + len(created):
        raise WorkspaceLifecycleError("staged database schema_object_count mismatch")
    schema_changed = bool(created)
    for name, table in before.items():
        rows, schema = after[name]["row_count"], after[name]["schema_fingerprint"]
        if schema != table["schema_fingerprint"]:
            schema_changed = True
            if name not in _RETAINED_LEDGER_TABLES:
                raise WorkspaceLifecycleError(f"staged database schema_fingerprint mismatch: {name}")
        # No archived liability or job is ever dropped, so these only grow.
        grows = name in _RETAINED_LEDGER_TABLES or name == "workflow_run_states"
        if rows < table["row_count"] or rows > table["row_count"] and not grows:
            raise WorkspaceLifecycleError(f"staged database row_count mismatch: {name}")
    if not schema_changed and actual.get("schema_fingerprint") != expected.get("schema_fingerprint"):
        raise WorkspaceLifecycleError("staged database schema_fingerprint mismatch")


def _validate_stage(
    stage: Path,
    loaded: _LoadedArchive,
    registry: WorkspaceStateRegistry,
    *,
    allow_database_mutation: bool = False,
) -> dict[str, Any]:
    source_manifest = loaded.manifest["workspace_manifest"]
    entries = _manifest_entries(source_manifest)
    _assert_required_canonical_paths(entries, registry)
    entries = {path: entry for path, entry in entries.items() if not reset_on_restore(path)}
    archive_entries = {
        item["logical_path"]: item
        for item in loaded.manifest.get("archive_entries", [])
        if isinstance(item, dict) and isinstance(item.get("logical_path"), str)
    }
    expected_paths = {
        logical_path
        for logical_path, entry in entries.items()
        if entry.get("file_type") == "directory"
        or entry.get("state_class") in _ARCHIVEABLE_STATE_CLASSES
        or entry.get("state_class") in _SECRET_STATE_CLASSES
    }
    required_paths = {
        logical_path
        for logical_path, entry in entries.items()
        if entry.get("file_type") == "directory"
            or entry.get("state_class") in _ARCHIVEABLE_STATE_CLASSES
            or (
                entry.get("state_class") in _SECRET_STATE_CLASSES
                and secret_file_required(registry.path_spec(logical_path))
            )
    }
    actual_paths: set[str] = set()
    for current, dirs, files in os.walk(stage, topdown=True, followlinks=False):
        current_path = Path(current)
        for name in list(dirs) + list(files):
            candidate = current_path / name
            _assert_not_symlink(candidate, label="staged workspace entry")
            logical_path = candidate.relative_to(stage).as_posix()
            registry.classify_path(logical_path)
            actual_paths.add(logical_path)
        dirs.sort()
        files.sort()
    allowed_extra = {registry.config.identity.synthetic_marker}
    if registry.config.identity.root_kind is WorkspaceRootKind.PRODUCTION:
        allowed_extra.update({_OWNER_LOCK_LOGICAL_PATH, VAULT_KEY_PATH})
    if not actual_paths.issubset(expected_paths | allowed_extra):
        unknown = sorted(actual_paths - expected_paths - allowed_extra)
        raise WorkspaceLifecycleError("staged workspace contains unknown entries: " + ", ".join(unknown))
    missing = sorted(required_paths - actual_paths)
    if missing:
        raise WorkspaceLifecycleError("staged workspace is missing required entries: " + ", ".join(missing))
    for logical_path in sorted(expected_paths):
        entry = entries[logical_path]
        target = _safe_entry_path(stage, logical_path, registry)
        if entry.get("file_type") == "directory":
            if not target.is_dir():
                raise WorkspaceLifecycleError(f"staged path is not a directory: {logical_path}")
            if stat.S_IMODE(target.stat().st_mode) != (int(entry.get("mode", 0)) & 0o7777):
                raise WorkspaceLifecycleError(f"staged directory permissions mismatch: {logical_path}")
            continue
        if entry.get("state_class") in _SECRET_STATE_CLASSES:
            if not target.is_file() or target.is_symlink():
                if not secret_file_required(registry.path_spec(logical_path)):
                    continue
                raise MissingSecretMaterialError(f"staged secret material is unavailable: {logical_path}")
            continue
        payload = _regular_file_bytes(target, label=f"staged workspace file {logical_path}")
        if allow_database_mutation and logical_path == registry.config.database_path:
            # Restore reconciliation may revoke sessions and block authority
            # rows, and it keeps the current inference ledger.  Schema and row
            # counts remain covered below; payload bytes are intentionally allowed to differ from the archive.
            continue
        if (allow_database_mutation and registry.config.identity.root_kind is WorkspaceRootKind.PRODUCTION
            and logical_path == "model-fabric-settings.json"):
            from src.workspace.accounting_witness import verify_restored_policy_reconciliation
            archived = loaded.payloads.get(logical_path)
            if archived is not None and verify_restored_policy_reconciliation(
                root=registry.config.identity.root, archived=archived, staged=payload):
                if stat.S_IMODE(target.stat().st_mode) != 0o600:
                    raise WorkspaceLifecycleError("reconciled provider policy permissions mismatch")
                continue
        archive_entry = archive_entries.get(logical_path)
        if not isinstance(archive_entry, dict):
            raise WorkspaceLifecycleError(f"staged canonical archive metadata is missing: {logical_path}")
        payload_digest = archive_entry.get("payload_sha256")
        if (
            len(payload) != int(entry.get("size_bytes", -1))
            or not isinstance(payload_digest, str)
            or _sha256_bytes(payload) != payload_digest
        ):
            raise WorkspaceLifecycleError(f"staged canonical hash mismatch: {logical_path}")
        if entry.get("digest_scope") == "content" and _sha256_bytes(payload) != entry.get("sha256"):
            raise WorkspaceLifecycleError(f"staged canonical hash mismatch: {logical_path}")
        if stat.S_IMODE(target.stat().st_mode) != (int(entry.get("mode", 0)) & 0o7777):
            raise WorkspaceLifecycleError(f"staged canonical permissions mismatch: {logical_path}")
    database_path = _safe_entry_path(stage, registry.config.database_path, registry)
    expected_database = source_manifest.get("database")
    if isinstance(expected_database, dict):
        actual_database = _sqlite_receipt(database_path, registry)
        if allow_database_mutation:
            _assert_reconciled_database(expected_database, actual_database)
        else:
            for field in ("schema_fingerprint", "table_count", "row_count", "schema_object_count"):
                if actual_database.get(field) != expected_database.get(field):
                    raise WorkspaceLifecycleError(f"staged database {field} mismatch")
        expected_contracts = expected_database.get("operator_contracts")
        actual_contracts = actual_database.get("operator_contracts")
        if isinstance(expected_contracts, dict) and isinstance(actual_contracts, dict):
            expected_binding = expected_contracts.get("work_board_routine_binding")
            actual_binding = actual_contracts.get("work_board_routine_binding")
            if (
                isinstance(expected_binding, dict)
                and bool(expected_binding.get("present"))
                and not (
                    isinstance(actual_binding, dict)
                    and bool(actual_binding.get("present"))
                    and actual_binding.get("table_name") == WORK_BOARD_ROUTINE_BINDING_TABLE
                )
            ):
                raise WorkspaceLifecycleError(
                    "staged database work-board routine binding contract is missing"
                )
    return {
        "canonical_entry_count": sum(
            1
            for entry in entries.values()
            if entry.get("state_class") in _ARCHIVEABLE_STATE_CLASSES
        ),
        "secret_entry_count": sum(
            1 for entry in entries.values() if entry.get("state_class") in _SECRET_STATE_CLASSES
        ),
        "derived_entries_rebuilt": False,
        "database_verified": isinstance(expected_database, dict),
    }


def _journal_path(backup_root: Path, restore_id: str) -> Path:
    return backup_root / restore_id / "restore-journal.json"


def _read_journal(
    path: Path,
    *,
    expected_restore_id: str | None = None,
    expected_workspace_id: str | None = None,
    expected_root_digest: str | None = None,
) -> dict[str, Any]:
    _assert_no_symlink_components(path, label="restore journal path")
    _assert_not_symlink(path, label="restore journal")
    try:
        raw = _regular_file_bytes(path, label="restore journal", max_bytes=MAX_JOURNAL_BYTES)
        value = json.loads(raw.decode("utf-8"))
    except WorkspaceLifecycleError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkspaceLifecycleError("restore journal is unreadable") from exc
    journal = _validate_journal(
        value,
        expected_restore_id=expected_restore_id,
        expected_workspace_id=expected_workspace_id,
        expected_root_digest=expected_root_digest,
    )
    # Some filesystems get another device number after a reboot. All generations
    # share one filesystem with this record (they are renamed between each other),
    # so its present number stands for theirs; the inodes still have to match.
    identities = [journal[name] for name in ("workspace_root_identity", "stage_root_identity", "promoted_root_identity")
                  if name in journal]
    if len({identity["device"] for identity in identities}) == 1:
        for identity in identities:
            identity["device"] = int(path.parent.stat().st_dev)
    return journal


def _journal_paths(root: Path, restore_id: str) -> tuple[Path, Path, Path, Path]:
    backup_root = workspace_backup_dir(root)
    record_root = backup_root / restore_id
    previous = record_root / "previous-workspace"
    current = record_root / "current-workspace"
    stage = workspace_restore_staging_dir(root) / restore_id
    return record_root, previous, current, stage


def _recovery_action(
    status: str,
    restore_id: str,
    *,
    active: str | None,
    previous_present: bool,
    current_present: bool,
    stage_present: bool,
) -> str | None:
    """Plan one recovery transition without changing filesystem state.

    ``active`` is the generation in place: ``original``, ``promoted`` or None.
    A journal is written after the move it records, also by recovery itself, so
    every status must accept the state one move further on (#1138).
    """
    moved = (previous_present, current_present, stage_present)
    if status in _PROMOTED_STATUSES:
        if active == "promoted":
            return None
        if active == "original" and moved == (False, True, False):
            return "confirmed_rollback"
        if active is None and previous_present and current_present:
            return "restored_previous"
        if active is None:
            raise WorkspaceLifecycleError(f"promoted restore {restore_id} has no active root")
    elif status == "staged":
        if active == "promoted" and moved == (True, False, False):
            return "confirmed_promotion"
        if active == "original" and not previous_present and not current_present:
            return "discarded_staging"
        if active is None and previous_present:
            return "promoted_staging" if stage_present else "restored_previous"
    elif status == "active_moved":
        if active == "promoted" and not stage_present:
            return "confirmed_promotion"
        if active == "original" and moved == (False, False, False):
            return "confirmed_rollback"
        if active is None and stage_present:
            return "promoted_staging"
        if active is None and previous_present:
            return "restored_previous"
    elif status == "rollback_active_moved":
        if active == "original" and moved == (False, True, False):
            return "confirmed_rollback"
        if active == "promoted" and moved == (False, False, False):
            return "confirmed_current"
        if active is None and previous_present:
            return "restored_previous"
        if active is None and current_present:
            return "restored_current"
    raise WorkspaceLifecycleError(f"restore {restore_id} has an ambiguous root state")


def _active_generation(root: Path, journal: dict[str, Any]) -> str | None:
    """Which of a journal's two generations is the active root; None when it is missing."""
    if not _path_present(root):
        return None
    actual = _root_identity(root, label="active workspace root")
    for name, expected in (("original", journal["workspace_root_identity"]),
                           ("promoted", journal.get("promoted_root_identity", journal["stage_root_identity"]))):
        if (actual["device"], actual["inode"]) == (expected["device"], expected["inode"]):
            return name
    raise WorkspaceLifecycleError("active workspace root identity changed")


def _validate_retained_generations(journal: dict[str, Any], *, previous: Path, current: Path, stage: Path) -> None:
    """Check every generation beside the active root against the journal identities."""
    stage_identity = journal["stage_root_identity"]
    if _path_present(previous):
        _assert_root_identity(previous, journal["workspace_root_identity"], label="pre-restore workspace root",
                              check_path_digest=False)
    if _path_present(stage):
        _assert_root_identity(stage, stage_identity, label="restore staging root")
    if _path_present(current):
        _assert_root_identity(current, journal.get("promoted_root_identity", stage_identity),
                              label="rollback workspace root", check_path_digest=False)


@_agent_process_fence(strict=True)
def restore_workspace(
    root: str | os.PathLike[str],
    archive_path: str | os.PathLike[str],
    *,
    registry: WorkspaceStateRegistry,
    confirm: bool = False,
    restore_id: str | None = None,
    interrupt_after_active_move: bool = False,
    retention: int | None = DEFAULT_RETENTION,
    reconcile_restore: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Stage, verify, and atomically promote a workspace archive.

    The optional interruption hook exists solely for deterministic recovery
    tests.  It leaves the journal at ``active_moved`` so
    :func:`recover_interrupted_restore` can complete or roll back the move.
    """
    if not confirm:
        raise WorkspaceLifecycleError("restore requires explicit confirm=True")
    resolved_root = canonical_workspace_root(root)
    _registry_root(resolved_root, registry)
    _require_production_fence(registry)
    if (
        registry.config.identity.root_kind is WorkspaceRootKind.PRODUCTION
        and reconcile_restore is None
    ):
        raise WorkspaceLifecycleError(
            "production restore requires an authority and derived-state reconciliation hook"
        )
    recover_interrupted_restore(resolved_root, registry=registry)
    root_identity = _root_identity(resolved_root, label="active workspace root")
    # Keep the lexical path intact until lstat: resolving first would turn a
    # symlinked archive into its target and defeat the fail-closed check.
    loaded = _load_archive(Path(archive_path).expanduser(), registry)
    if loaded.manifest.get("workspace_id") != registry.config.identity.workspace_id:
        raise InvalidWorkspaceArchiveError("archive workspace identity does not match target")
    restore_id = _safe_restore_id(restore_id)
    backup_root = workspace_backup_dir(resolved_root)
    staging_root = workspace_restore_staging_dir(resolved_root)
    record_root, previous, _current, stage = _journal_paths(resolved_root, restore_id)
    _ensure_directory(backup_root, label="workspace backup directory")
    _ensure_directory(staging_root, label="workspace restore staging directory")
    if _path_present(record_root) or _path_present(stage):
        raise WorkspaceLifecycleError("restore_id already has an active record")
    _ensure_directory(record_root, label="workspace restore record")
    _ensure_directory(stage, label="workspace restore staging root")
    journal_file = _journal_path(backup_root, restore_id)
    try:
        stage_receipt = _materialize_stage(
            root=resolved_root,
            stage=stage,
            loaded=loaded,
            registry=registry,
        )
        staged_root_identity = _root_identity(stage, label="restore staging root")
        if reconcile_restore is not None:
            reconciliation = reconcile_restore(
                root=resolved_root,
                stage=stage,
                source_manifest=loaded.manifest["workspace_manifest"],
                registry=registry,
            )
            if not isinstance(reconciliation, dict) or reconciliation.get("status") != "ready":
                raise WorkspaceLifecycleError("restore reconciliation did not produce a ready receipt")
            # Re-check the stage after the hook has changed the database and
            # intentionally removed stale optional credentials/derived state.
            validated_receipt = _validate_stage(
                stage,
                loaded,
                registry,
                allow_database_mutation=True,
            )
            stage_receipt.update(validated_receipt)
            stage_receipt["restore_reconciliation"] = reconciliation
        journal = {
            "journal_version": JOURNAL_VERSION,
            "restore_id": restore_id,
            "status": "staged",
            "workspace_id": registry.config.identity.workspace_id,
            "workspace_root_digest": _workspace_root_digest(resolved_root),
            "workspace_root_identity": root_identity,
            "stage_root_identity": staged_root_identity,
            "archive_manifest_sha256": loaded.manifest["manifest_sha256"],
            "previous_name": f"{restore_id}/previous-workspace",
            "stage_name": f"{restore_id}",
            "created_at": _utc_timestamp(),
            "stage_receipt": stage_receipt,
        }
        _assert_root_identity(
            resolved_root,
            root_identity,
            label="active workspace root before promotion",
        )
        _write_journal(journal_file, journal)
        _replace_root(
            resolved_root,
            previous,
            label="pre-restore root move",
            expected_identity=root_identity,
        )
        _assert_root_identity(
            previous,
            root_identity,
            label="pre-restore workspace root",
            check_path_digest=False,
        )
        _fsync_directory(resolved_root.parent)
        journal["status"] = "active_moved"
        _write_journal(journal_file, journal)
        if interrupt_after_active_move:
            raise InterruptedWorkspaceRestore("restore interrupted after active workspace move")
        _assert_root_identity(
            stage,
            staged_root_identity,
            label="restore staging root before promotion",
        )
        if _path_present(resolved_root):
            raise WorkspaceLifecycleError("active workspace root reappeared during promotion")
        _replace_root(
            stage,
            resolved_root,
            label="staged workspace promotion",
            expected_identity=staged_root_identity,
        )
        _assert_root_identity(
            resolved_root,
            staged_root_identity,
            label="promoted workspace root",
            check_path_digest=False,
        )
        _fsync_directory(resolved_root.parent)
        journal["status"] = "promoted"
        journal["promoted_root_identity"] = staged_root_identity
        journal["completed_at"] = _utc_timestamp()
        _write_journal(journal_file, journal)
        cleanup_receipt: dict[str, Any] = {"status": "skipped"}
        if retention is not None:
            try:
                cleanup_receipt = cleanup_workspace_backups(
                    resolved_root, registry=registry, keep=retention,
                    include_archives=False)  # the operator's backups are never removed
            except (OSError, WorkspaceLifecycleError):
                # The restore itself is finished; the next one tries again.
                cleanup_receipt = {"status": "failed", "detail": "Old restore records could not be removed."}
        return {
            "status": "restored",
            "restore_id": restore_id,
            "archive_manifest_sha256": loaded.manifest["manifest_sha256"],
            "stage_receipt": stage_receipt,
            "secret_values_included": False,
            "rollback_available": previous.exists(),
            "cleanup": cleanup_receipt,
        }
    except InterruptedWorkspaceRestore:
        raise
    except Exception:
        # Preserve the journal and moved roots for explicit recovery if the
        # promotion fails.  A future process can make the state whole without
        # guessing which root is authoritative.
        if not _path_present(journal_file):
            _remove_tree(stage, label="failed restore staging root")
            _remove_tree(record_root, label="failed restore record")
        raise


def _record_in_flight(status: str, *, current_present: bool) -> bool:
    """Whether a journal describes an unfinished restore or rollback."""
    # A rollback moves the promoted workspace aside before it records that.
    return status in _RECOVERY_IN_FLIGHT_STATUSES or (status in _PROMOTED_STATUSES and current_present)


def _holds_only_journal_staging(record_root: Path) -> bool:
    """Whether a record has no more than the temporary file of its first journal write."""
    return record_root.is_dir() and all(
        item.name.startswith(".restore-journal.json.") and item.name.endswith(".tmp")
        and item.is_file() and not item.is_symlink() for item in record_root.iterdir())


def interrupted_restore_root(root: str | os.PathLike[str]) -> Path | None:
    """A generation that an unfinished restore or rollback moved aside, if there is one.

    Read-only. Every generation shares the owner lock's inode, so the returned
    directory can be fenced while the workspace itself is missing.
    """
    resolved_root = canonical_workspace_root(root)
    backup_root = workspace_backup_dir(resolved_root)
    if not backup_root.is_dir() or backup_root.is_symlink():
        return None
    for record_root in sorted(backup_root.iterdir(), key=lambda item: item.name):
        journal_file = _journal_path(backup_root, record_root.name)
        if not _RESTORE_ID_PATTERN.fullmatch(record_root.name) or not _path_present(journal_file):
            continue
        _record, previous, current, _stage = _journal_paths(resolved_root, record_root.name)
        try:
            status = _read_journal(journal_file)["status"]
        except WorkspaceLifecycleError:
            continue  # a damaged or foreign old record says nothing about this workspace
        if not _record_in_flight(status, current_present=_path_present(current)):
            continue
        for moved in (previous, current):
            if _path_present(moved):
                return moved
    return None


@_agent_process_fence(strict=False)
def recover_interrupted_restore(
    root: str | os.PathLike[str],
    *,
    registry: WorkspaceStateRegistry,
) -> dict[str, Any]:
    """Recover journaled staged/half-promoted restores without guessing.

    Every candidate journal and sidecar state is preflighted before the first
    recovery transition.  The registry is required so the journal's workspace
    identity and production maintenance fence policy are always explicit.
    """
    resolved_root = canonical_workspace_root(root)
    _registry_root(resolved_root, registry)
    _require_production_fence(registry)
    expected_workspace_id = registry.config.identity.workspace_id
    expected_root_digest = _workspace_root_digest(resolved_root)
    backup_root = workspace_backup_dir(resolved_root)
    staging_root = workspace_restore_staging_dir(resolved_root)
    if not _path_present(backup_root):
        return {"status": "clean", "recovered": []}
    _assert_no_symlink_components(backup_root, label="workspace backup directory")
    _assert_not_symlink(backup_root, label="workspace backup directory")
    _assert_no_symlink_components(staging_root, label="workspace restore staging directory")
    _assert_not_symlink(staging_root, label="workspace restore staging directory")

    # Do not mutate a valid earlier record until every later candidate has
    # passed journal, identity, symlink, and root-state validation.
    preflight_candidates: list[dict[str, Any]] = []
    orphan_records: list[tuple[Path, Path]] = []
    orphan_ids: set[str] = set()
    for record_root in sorted(backup_root.iterdir(), key=lambda item: item.name):
        if not _RESTORE_ID_PATTERN.fullmatch(record_root.name):
            continue
        _assert_no_symlink_components(record_root, label="restore record path")
        _assert_not_symlink(record_root, label="restore record root")
        if not record_root.is_dir():
            raise WorkspaceLifecycleError(f"restore record {record_root.name} is not a directory")
        journal_file = record_root / "restore-journal.json"
        _assert_no_symlink_components(journal_file, label="restore journal path")
        if not _path_present(journal_file):
            restore_id = record_root.name
            _record_root, previous, current, stage = _journal_paths(resolved_root, restore_id)
            for path, label in (
                (resolved_root, "active workspace root"),
                (previous, "previous workspace root"),
                (current, "rollback workspace root"),
                (stage, "restore staging root"),
            ):
                _assert_no_symlink_components(path, label=label)
                _assert_not_symlink(path, label=label)
            if (
                _path_present(resolved_root)
                and not _path_present(previous)
                and not _path_present(current)
                and _holds_only_journal_staging(record_root)
            ):
                # Interrupted while unpacking: the journal comes before the first
                # move, so the staging copy is no one's workspace.
                orphan_records.append((record_root, stage))
                orphan_ids.add(restore_id)
                continue
            raise WorkspaceLifecycleError(
                f"restore record {record_root.name} journal is missing; manual recovery is required"
            )
        restore_id = record_root.name
        journal = _read_journal(
            journal_file,
            expected_restore_id=restore_id,
            expected_workspace_id=expected_workspace_id,
            expected_root_digest=expected_root_digest,
        )
        _record_root, previous, current, stage = _journal_paths(resolved_root, restore_id)
        for path, label in (
            (resolved_root, "active workspace root"),
            (previous, "previous workspace root"),
            (current, "rollback workspace root"),
            (stage, "restore staging root"),
        ):
            _assert_no_symlink_components(path, label=label)
            _assert_not_symlink(path, label=label)
        active_present = _path_present(resolved_root)
        previous_present = _path_present(previous)
        current_present = _path_present(current)
        stage_present = _path_present(stage)
        preflight_candidates.append(
            {
                "record_root": record_root,
                "journal_file": journal_file,
                "journal": journal,
                "restore_id": restore_id,
                "previous": previous,
                "current": current,
                "stage": stage,
                "active_present": active_present,
                "previous_present": previous_present,
                "current_present": current_present,
                "stage_present": stage_present,
            }
        )

    # One record can still describe the active root: the unfinished one, or with
    # none unfinished the newest promoted one. Every other record was settled when
    # a later restore or rollback replaced the root it names; only its own retained
    # generations are checked.
    def age(candidate: dict[str, Any]) -> tuple[float, str]:
        return datetime.fromisoformat(candidate["journal"]["created_at"]).timestamp(), candidate["restore_id"]

    relevant = [candidate for candidate in preflight_candidates
                if _record_in_flight(candidate["journal"]["status"], current_present=candidate["current_present"])]
    if not relevant and preflight_candidates:
        promoted = [candidate for candidate in preflight_candidates if candidate["journal"]["status"] in _PROMOTED_STATUSES]
        relevant = [max(promoted or preflight_candidates, key=age)]
    for candidate in preflight_candidates:
        _validate_retained_generations(
            candidate["journal"], previous=candidate["previous"], current=candidate["current"], stage=candidate["stage"])
    actionable: list[dict[str, Any]] = []
    for candidate in relevant:
        status = candidate["journal"]["status"]
        if status in _SETTLED_STATUSES:
            # Either generation may have stayed; the checks above still bind the retained ones.
            if not candidate["active_present"]:
                raise WorkspaceLifecycleError(f"completed restore {candidate['restore_id']} has no active root")
            continue
        candidate["action"] = _recovery_action(
            status,
            candidate["restore_id"],
            active=_active_generation(resolved_root, candidate["journal"]),
            previous_present=candidate["previous_present"],
            current_present=candidate["current_present"],
            stage_present=candidate["stage_present"],
        )
        if candidate["action"] is not None:
            actionable.append(candidate)
    if len(actionable) > 1:
        raise WorkspaceLifecycleError("multiple restore records require recovery")

    recovered: list[dict[str, Any]] = []
    for record_root, stage in orphan_records:
        _remove_tree(stage, label="unjournaled restore staging root")
        _remove_tree(record_root, label="unjournaled restore record")
        recovered.append(
            {"restore_id": record_root.name, "action": "discarded_unjournaled_record"}
        )
    if orphan_records:
        _fsync_directory(backup_root)
        if _path_present(staging_root):
            _fsync_directory(staging_root)

    for candidate in actionable:
        journal, action = candidate["journal"], candidate["action"]
        previous, current, stage = candidate["previous"], candidate["current"], candidate["stage"]
        promoted_identity = journal.get("promoted_root_identity", journal["stage_root_identity"])
        if action == "discarded_staging":
            _remove_tree(stage, label="abandoned restore staging root")
        elif action in {"promoted_staging", "restored_previous", "restored_current"}:
            source, identity, lock_holder = {
                "promoted_staging": (stage, promoted_identity, previous),
                "restored_previous": (previous, journal["workspace_root_identity"], current),
                "restored_current": (current, promoted_identity, None),
            }[action]
            if lock_holder is not None and _path_present(lock_holder):
                _ensure_owner_lock_handoff(lock_holder, source, registry)
            _replace_root(source, resolved_root, label="recovered workspace move",
                          expected_identity=identity, check_path_digest=False)
            _assert_root_identity(resolved_root, identity, label="recovered workspace root", check_path_digest=False)
            _fsync_directory(resolved_root.parent)
        if action in {"promoted_staging", "confirmed_promotion"}:
            journal["status"] = "recovered_promoted"
            journal["promoted_root_identity"] = promoted_identity
        else:
            journal["status"] = "staging_discarded" if action == "discarded_staging" else "recovered_rollback"
        journal["recovered_at"] = _utc_timestamp()
        _write_journal(candidate["journal_file"], journal)
        recovered.append({"restore_id": candidate["restore_id"], "action": action})
    return {"status": "recovered" if recovered else "clean", "recovered": recovered}


@_agent_process_fence(strict=False)
def rollback_workspace(
    root: str | os.PathLike[str],
    restore_id: str,
    *,
    registry: WorkspaceStateRegistry | None = None,
    reconcile_rollback: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Atomically swap the current root with a retained pre-restore root.

    A registry is mandatory so the journal workspace identity is checked
    before any rollback transition can move a root.
    """
    if registry is None:
        raise WorkspaceLifecycleError("rollback requires a workspace registry identity")
    resolved_root = canonical_workspace_root(root)
    _registry_root(resolved_root, registry)
    _require_production_fence(registry)
    restore_id = _safe_restore_id(restore_id)
    backup_root = workspace_backup_dir(resolved_root)
    journal_file = _journal_path(backup_root, restore_id)
    journal = _read_journal(
        journal_file,
        expected_restore_id=restore_id,
        expected_workspace_id=registry.config.identity.workspace_id,
        expected_root_digest=_workspace_root_digest(resolved_root),
    )
    if journal.get("status") not in {"promoted", "recovered_promoted"}:
        raise WorkspaceLifecycleError("restore is not in a rollback-capable state")
    _record_root, previous, current, stage = _journal_paths(resolved_root, restore_id)
    _assert_no_symlink_components(resolved_root, label="active workspace root")
    _assert_no_symlink_components(previous, label="pre-restore workspace root")
    _assert_root_identity(
        resolved_root,
        journal.get("promoted_root_identity", journal["stage_root_identity"]),
        label="active workspace root before rollback",
        check_path_digest=False,
    )
    _assert_root_identity(
        previous,
        journal["workspace_root_identity"],
        label="pre-restore workspace root",
        check_path_digest=False,
    )
    _assert_not_symlink(current, label="rollback workspace root")
    _assert_not_symlink(stage, label="restore staging root")
    if _path_present(current) or _path_present(stage):
        raise WorkspaceLifecycleError("rollback target has an ambiguous sidecar")
    rollback_reconciliation = None
    if reconcile_rollback is not None:
        rollback_reconciliation = reconcile_rollback(
            active=resolved_root,
            target=previous,
            registry=registry,
        )
        if (
            not isinstance(rollback_reconciliation, dict)
            or rollback_reconciliation.get("status") != "ready"
        ):
            raise WorkspaceLifecycleError("rollback reconciliation did not produce a ready receipt")
        _assert_root_identity(
            previous,
            journal["workspace_root_identity"],
            label="pre-restore workspace root after reconciliation",
            check_path_digest=False,
        )
    _replace_root(
        resolved_root,
        current,
        label="rollback active root move",
        expected_identity=journal.get("promoted_root_identity", journal["stage_root_identity"]),
        check_path_digest=False,
    )
    _assert_root_identity(
        current,
        journal.get("promoted_root_identity", journal["stage_root_identity"]),
        label="rollback workspace root",
        check_path_digest=False,
    )
    _fsync_directory(resolved_root.parent)
    journal["status"] = "rollback_active_moved"
    _write_journal(journal_file, journal)
    try:
        _assert_root_identity(
            previous,
            journal["workspace_root_identity"],
            label="pre-restore workspace root",
            check_path_digest=False,
        )
        if _path_present(resolved_root):
            raise WorkspaceLifecycleError("active workspace root reappeared during rollback")
        _ensure_owner_lock_handoff(current, previous, registry)
        _replace_root(
            previous,
            resolved_root,
            label="rollback workspace promotion",
            expected_identity=journal["workspace_root_identity"],
            check_path_digest=False,
        )
        _assert_root_identity(
            resolved_root,
            journal["workspace_root_identity"],
            label="rolled-back workspace root",
        )
        _fsync_directory(resolved_root.parent)
    except Exception:
        raise
    journal["status"] = "rolled_back"
    journal["rolled_back_at"] = _utc_timestamp()
    _write_journal(journal_file, journal)
    return {
        "status": "rolled_back",
        "restore_id": restore_id,
        "rollback_available": False,
        "rollback_reconciliation": rollback_reconciliation,
        "secret_values_included": False,
    }


def cleanup_workspace_backups(
    root: str | os.PathLike[str],
    *,
    registry: WorkspaceStateRegistry,
    keep: int = DEFAULT_RETENTION,
    include_archives: bool = True,
) -> dict[str, Any]:
    """Remove only old derived backup records/archives, with bounded retention."""
    if not isinstance(keep, int) or keep < 0 or keep > 100:
        raise WorkspaceLifecycleError("backup retention must be an integer from 0 through 100")
    resolved_root = canonical_workspace_root(root)
    _registry_root(resolved_root, registry)
    _require_production_fence(registry)
    backup_root = workspace_backup_dir(resolved_root)
    if not backup_root.exists():
        return {"status": "clean", "retained": [], "removed": []}
    _assert_not_symlink(backup_root, label="workspace backup directory")
    candidates = [
        item
        for item in backup_root.iterdir()
        if (include_archives and item.name.startswith("backup-") and item.name.endswith(".seraph.zip"))
        or _RESTORE_ID_PATTERN.fullmatch(item.name)
    ]
    candidates.sort(key=lambda item: item.stat().st_mtime_ns, reverse=True)

    def status_of(record: Path) -> str | None:
        try:
            return _read_journal(_journal_path(backup_root, record.name), expected_restore_id=record.name)["status"]
        except (OSError, WorkspaceLifecycleError):
            return None

    # Generations that can still be rolled back to have their own allowance.
    usable = [item for item in candidates if item.is_dir() and not item.is_symlink() and status_of(item) in _PROMOTED_STATUSES]
    others = [item for item in candidates if item not in usable]
    retained = usable[:keep] + others[:keep]
    removed: list[str] = []
    for leftover in backup_root.glob(f"{_REMOVING_PREFIX}*"):
        _remove_tree(leftover, label="partly removed backup record")
    for candidate in usable[keep:] + others[keep:]:
        if candidate.is_symlink():
            raise WorkspaceLifecycleError("backup retention encountered a symlink")
        if candidate.is_dir():
            journal_file = candidate / "restore-journal.json"
            if not _path_present(journal_file):
                # A crash before the journal write may leave an empty record.
                # Only that provably empty record and its empty staging sibling
                # may be discarded by retention; any evidence is operator
                # recovery material and must remain fail-closed.
                stage = workspace_restore_staging_dir(resolved_root) / candidate.name
                if not _is_empty_directory(candidate, label=f"unjournaled backup record {candidate.name}"):
                    continue
                if not _is_empty_directory(stage, label=f"unjournaled staging root {candidate.name}"):
                    continue
                _remove_tree(stage, label=f"empty unjournaled staging root {candidate.name}")
                _remove_tree(candidate, label=f"empty unjournaled backup record {candidate.name}")
                removed.append(candidate.name)
                continue
            journal = _read_journal(
                journal_file,
                expected_restore_id=candidate.name,
                expected_root_digest=_workspace_root_digest(resolved_root),
            )
            if journal.get("status") in _RECOVERY_IN_FLIGHT_STATUSES:
                continue
            # Renamed first: a record whose removal is interrupted must not look like one to recover.
            doomed = backup_root / f"{_REMOVING_PREFIX}{candidate.name}"
            os.replace(candidate, doomed)
            _fsync_directory(backup_root)
            _remove_tree(doomed, label=f"old backup record {candidate.name}")
        elif candidate.is_file():
            candidate.unlink()
        else:
            raise WorkspaceLifecycleError(f"backup retention found unsupported entry: {candidate.name}")
        removed.append(candidate.name)
    if removed:
        _fsync_directory(backup_root)
    return {
        "status": "cleaned" if removed else "clean",
        "retained": [item.name for item in retained],
        "removed": removed,
        "retention": keep,
    }


__all__ = [
    "ARCHIVE_FORMAT",
    "ARCHIVE_VERSION",
    "DEFAULT_RETENTION",
    "MAX_ARCHIVE_BYTES",
    "MAX_ARCHIVE_MEMBERS",
    "MAX_ARCHIVE_MEMBER_BYTES",
    "MAX_ARCHIVE_UNCOMPRESSED_BYTES",
    "MAX_JOURNAL_BYTES",
    "InterruptedWorkspaceRestore",
    "InvalidWorkspaceArchiveError",
    "MissingSecretMaterialError",
    "WorkspaceLifecycleError",
    "backup_workspace",
    "cleanup_workspace_backups",
    "recover_interrupted_restore",
    "interrupted_restore_root",
    "restore_workspace",
    "rollback_workspace",
    "workspace_backup_dir",
    "workspace_restore_staging_dir",
]

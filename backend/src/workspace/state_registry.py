"""Read-only, deterministic workspace inventory primitives.

This module deliberately owns no lifecycle, scheduler, vault, archive, or
database-engine behavior.  A caller supplies an explicit workspace identity
and a relative path classification allow-list.  Synthetic fixtures and the
configured production workspace use the same registry for path classification
and inventory.  The bounded backup and restore helpers in ``lifecycle.py``
consume this registry contract.

Secret/recovery files are never opened.  Their manifest ``sha256`` is a
deterministic digest of redacted metadata, marked by ``digest_scope``; this
keeps the manifest useful for change detection without loading key material.
Filesystem enumeration and regular-file hashing are bounded by the explicit
limits on ``WorkspaceConfig``.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
import stat
from typing import Any, Mapping
import unicodedata
from urllib.parse import quote


class WorkspaceStateError(ValueError):
    """Base error for invalid or unsafe workspace state."""


class AmbiguousWorkspaceRootsError(WorkspaceStateError):
    """Raised when two classifications could own the same path."""


class UnknownWorkspacePathError(WorkspaceStateError):
    """Raised when an entry is not covered by the explicit registry.

    ``logical_path`` names the workspace-relative entry when the refusal is about one entry.
    """

    def __init__(self, message: str, *, logical_path: str | None = None):
        super().__init__(message)
        self.logical_path = logical_path


class UnsupportedWorkspaceEntryError(WorkspaceStateError):
    """Raised for links, devices, sockets, FIFOs, or other unsafe entries."""


_INVENTORY_LIMIT_REASON_CODES: dict[str, str] = {
    "max_entries": "workspace_inventory_entry_limit_exceeded",
    "max_depth": "workspace_inventory_depth_limit_exceeded",
    "max_total_bytes": "workspace_inventory_total_bytes_limit_exceeded",
    "max_file_bytes": "workspace_inventory_file_bytes_limit_exceeded",
}


class UnarchivableNameError(WorkspaceStateError):
    """A workspace entry whose name no archive can hold."""

    def __init__(self, logical_path: str, message: str) -> None:
        super().__init__(message)
        self.logical_path = logical_path


class WorkspaceInventoryLimitError(WorkspaceStateError):
    """Raised when inventory work reaches a configured resource bound."""

    def __init__(self, limit_name: str, configured_limit: int, observed: int) -> None:
        if limit_name not in _INVENTORY_LIMIT_REASON_CODES:
            raise ValueError(f"unknown workspace inventory limit: {limit_name}")
        self.limit_name = limit_name
        self.configured_limit = configured_limit
        self.observed = observed
        super().__init__(f"workspace inventory {limit_name} limit exceeded")

    @property
    def reason_code(self) -> str:
        return _INVENTORY_LIMIT_REASON_CODES[self.limit_name]

    def as_receipt(self) -> dict[str, int | str]:
        """Return bounded, non-sensitive operator metadata for this breach."""
        return {
            "name": self.limit_name,
            "configured": self.configured_limit,
            "observed": self.observed,
        }


# These defaults bound ordinary production inventory while leaving room for
# the current local workspace's reports, screenshots, and runtime metadata.
DEFAULT_MAX_INVENTORY_ENTRIES = 4096
DEFAULT_MAX_INVENTORY_DEPTH = 32
DEFAULT_MAX_INVENTORY_TOTAL_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_INVENTORY_FILE_BYTES = 128 * 1024 * 1024


# Derived directories the runtime rebuilds or runs without. No archive holds their
# files, so the production inventory does not list them or count them (#1138).
REBUILT_DIRECTORIES = ("lance", ".seraph-extension-snapshots", "local-runtime-profile-receipts")
# Scratch and cached files are not archived either, so what is in there cannot stop a backup.
_UNARCHIVED_DIRECTORIES = ("cache", "tmp", ".model-fabric", "models")
VAULT_KEY_PATH = ".vault-key"


def secret_file_required(spec: "WorkspacePathSpec") -> bool:
    """Whether a workspace needs this secret file: no key file exists when the operator configures the key."""
    return spec.required and not (
        spec.logical_path == VAULT_KEY_PATH and os.environ.get("VAULT_ENCRYPTION_KEY", "").strip())


def _positive_inventory_limit(value: object, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise WorkspaceStateError(f"{field_name} must be a positive integer")
    return value


class WorkspaceRootKind(str, Enum):
    """Root scopes supported by the workspace inventory contract."""

    SYNTHETIC_FIXTURE = "synthetic_fixture"
    PRODUCTION = "production"


class WorkspaceStateClass(str, Enum):
    CANONICAL = "canonical"
    SECRET_RECOVERY = "secret/recovery"
    SECRET = "secret"
    DERIVED = "derived"
    CACHE = "cache"
    EXTERNAL_REFERENCE = "external-reference"
    DISPOSABLE = "disposable"


# M6's binding is canonical operator intent.  Keep this contract at the
# workspace inventory boundary so backup/restore and production receipts can
# name the exact SQLite object without exposing rows or procedure content.
WORK_BOARD_ROUTINE_BINDING_TABLE = "work_board_routine_bindings"
PROCEDURE_V2_BINDING_TABLE = "procedure_v2_bindings"
WORK_BOARD_INPUT_ARTIFACT_TABLE = "work_board_input_artifacts"
WORK_BOARD_INPUT_ARTIFACT_ROOT = "artifacts/work-board/inputs"
CALENDAR_PREP_RECEIPT_TABLE = "calendar_prep_receipts"
CALENDAR_RESULT_ARTIFACT_ROOT = "artifacts/work-board/calendar"
REPO_REPAIR_SOURCE_PACKET_TABLE = "repo_repair_source_packets"
REPO_REPAIR_PROPOSAL_TABLE = "repo_repair_proposals"
REPO_REPAIR_EGRESS_CONSENT_TABLE = "repo_repair_egress_consents"
REPO_REPAIR_SOURCE_ARTIFACT_ROOT = "artifacts/repo-repair/source"
REPO_REPAIR_MODEL_ARTIFACT_ROOT = "artifacts/repo-repair/model"
REPO_REPAIR_PATCH_ARTIFACT_ROOT = "artifacts/repo-repair/patch"
MAIL_LABEL_BINDING_TABLE = "mail_label_bindings"
MAIL_READ_CONSENT_TABLE = "mail_read_consents"
MAIL_MESSAGE_BINDING_TABLE = "mail_message_bindings"
MAIL_WATCH_STATE_TABLE = "mail_watch_states"
MAIL_PRIVATE_ARTIFACT_ROOT = "artifacts/mail/private"


def work_board_routine_binding_contract(*, present: bool | None) -> dict[str, Any]:
    """Return the redacted inventory contract for the M6 binding table."""

    return {
        "schema_version": "seraph.work-board-routine-binding.v1",
        "table_name": WORK_BOARD_ROUTINE_BINDING_TABLE,
        "state_class": WorkspaceStateClass.CANONICAL.value,
        "backup_scope": "canonical_sqlite",
        "present": None if present is None else bool(present),
    }


def procedure_v2_binding_contract(*, present: bool | None) -> dict[str, Any]:
    """Return the redacted inventory contract for reviewed procedure fences."""

    return {
        "schema_version": "seraph.procedure-v2-binding.v1",
        "table_name": PROCEDURE_V2_BINDING_TABLE,
        "state_class": WorkspaceStateClass.CANONICAL.value,
        "backup_scope": "canonical_sqlite",
        "metadata_only": True,
        "source_content_included": False,
        "present": None if present is None else bool(present),
    }


def work_board_input_artifact_contract(*, present: bool | None) -> dict[str, Any]:
    """Return the redacted inventory contract for typed board inputs."""

    return {
        "schema_version": "seraph.work-board-input-artifact.v1",
        "table_name": WORK_BOARD_INPUT_ARTIFACT_TABLE,
        "state_class": WorkspaceStateClass.CANONICAL.value,
        "backup_scope": "canonical_sqlite",
        "payload_root": WORK_BOARD_INPUT_ARTIFACT_ROOT,
        "secret_like_capabilities_rejected": True,
        "present": None if present is None else bool(present),
    }


def calendar_prep_receipt_contract(*, present: bool | None) -> dict[str, Any]:
    """Describe Calendar prep metadata without exporting provider content."""

    return {
        "schema_version": "seraph.calendar-prep-receipt.v1",
        "table_name": CALENDAR_PREP_RECEIPT_TABLE,
        "state_class": WorkspaceStateClass.CANONICAL.value,
        "backup_scope": "canonical_sqlite",
        "result_root": CALENDAR_RESULT_ARTIFACT_ROOT,
        "provider_identity_encrypted": True,
        "memory_status_required": "no_learning",
        "present": None if present is None else bool(present),
    }


def repo_repair_contract(*, present: Mapping[str, bool | None] | None) -> dict[str, Any]:
    """Describe private repository-repair provenance without exporting source."""

    values = dict(present or {})
    return {
        "schema_version": "seraph.repo-repair.v1",
        "tables": {
            REPO_REPAIR_SOURCE_PACKET_TABLE: values.get(REPO_REPAIR_SOURCE_PACKET_TABLE),
            REPO_REPAIR_PROPOSAL_TABLE: values.get(REPO_REPAIR_PROPOSAL_TABLE),
            REPO_REPAIR_EGRESS_CONSENT_TABLE: values.get(REPO_REPAIR_EGRESS_CONSENT_TABLE),
        },
        "artifact_roots": [
            REPO_REPAIR_SOURCE_ARTIFACT_ROOT,
            REPO_REPAIR_MODEL_ARTIFACT_ROOT,
            REPO_REPAIR_PATCH_ARTIFACT_ROOT,
        ],
        "state_class": WorkspaceStateClass.CANONICAL.value,
        "data_class": "private_code",
        "backup_scope": "canonical_sqlite_and_owner_artifacts",
        "generic_projection": "metadata_only",
        "owner_bound": True,
        "remote_egress_requires_explicit_consent": True,
        "memory_status_required": "no_learning",
        "present": all(value is True for value in values.values()) if values else None,
    }


def mail_source_contract(*, present: bool | None) -> dict[str, Any]:
    """Describe owner-private Mail source metadata without exporting content."""

    return {
        "schema_version": "seraph.mail-source.v1",
        "tables": [
            MAIL_LABEL_BINDING_TABLE,
            MAIL_READ_CONSENT_TABLE,
            MAIL_MESSAGE_BINDING_TABLE,
            MAIL_WATCH_STATE_TABLE,
        ],
        "state_class": WorkspaceStateClass.CANONICAL.value,
        "backup_scope": "canonical_sqlite",
        "private_artifact_root": MAIL_PRIVATE_ARTIFACT_ROOT,
        "provider_identity_encrypted": True,
        "body_cache": False,
        "generic_diagnostics_redact_content": True,
        "present": None if present is None else bool(present),
    }


# This is intentionally a small, stable vocabulary for operator and migration
# consumers.  The state class remains the authoritative classification; these
# roles make the payload/rebuild/cache/secret boundary explicit in a manifest
# without exposing host paths or file contents.
_STATE_CLASS_ROLES: dict[str, str] = {
    WorkspaceStateClass.CANONICAL.value: "canonical_payload",
    WorkspaceStateClass.SECRET_RECOVERY.value: "secret_recovery",
    WorkspaceStateClass.SECRET.value: "secret",
    WorkspaceStateClass.DERIVED.value: "rebuildable",
    WorkspaceStateClass.CACHE.value: "cache",
    WorkspaceStateClass.EXTERNAL_REFERENCE.value: "external_reference",
    WorkspaceStateClass.DISPOSABLE.value: "disposable",
}


class AgentWorkspaceAccess(str, Enum):
    """File access an agent tool may take on one workspace path.

    Runtime code owns its registry paths through dedicated APIs; this is the
    narrower view exposed to agent file tools, which must not bypass those
    owners.
    """

    READ_WRITE = "read_write"
    READ_ONLY = "read_only"
    DENIED = "denied"


_AGENT_ACCESS_RANK = {
    AgentWorkspaceAccess.READ_WRITE: 0,
    AgentWorkspaceAccess.READ_ONLY: 1,
    AgentWorkspaceAccess.DENIED: 2,
}
_DATABASE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def _strictest_agent_access(accesses: Any) -> AgentWorkspaceAccess:
    return max(accesses, key=_AGENT_ACCESS_RANK.__getitem__, default=AgentWorkspaceAccess.READ_WRITE)


def _is_under_any(logical_path: str, roots: frozenset[str]) -> bool:
    return any(logical_path == root or logical_path.startswith(f"{root}/") for root in roots)


class ExternalReferencePolicy(str, Enum):
    """Non-secret policies for logical references that are not local paths."""

    CONSENTED_LOGICAL_ROOT = "consented-logical-root"
    PAIRED_EDGE_REFERENCE = "paired-edge-reference"


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_json(value: object) -> str:
    return _sha256_bytes(_canonical_json(value).encode("utf-8"))


def _inventory_failure_reason(exc: WorkspaceStateError) -> str:
    """Map an internal inventory failure to a redacted operator code."""
    if isinstance(exc, WorkspaceInventoryLimitError):
        return exc.reason_code
    if isinstance(exc, UnsupportedWorkspaceEntryError):
        return "unsupported_or_symlink_entry"
    if isinstance(exc, UnknownWorkspacePathError):
        return "unknown_workspace_path"
    if isinstance(exc, AmbiguousWorkspaceRootsError):
        return "ambiguous_workspace_roots"
    message = str(exc).lower()
    if "escapes root" in message:
        return "workspace_path_escape"
    if "database" in message or "sqlite" in message:
        return "database_inventory_failed"
    if "required secret workspace path" in message:
        return "required_secret_missing"
    if "declared workspace path" in message:
        return "declared_path_missing"
    if "root" in message:
        return "workspace_root_invalid"
    return "workspace_inventory_failed"


def _inventory_receipt_id(
    workspace_id: str,
    root_kind: str,
    status: str,
    reasons: list[str],
) -> str:
    digest = _sha256_json(
        {
            "workspace_id": workspace_id,
            "root_kind": root_kind,
            "status": status,
            "reasons": sorted(reasons),
        }
    )
    return f"workspace-inventory-{digest[:24]}"


def _normalize_relative_path(value: str, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceStateError(f"{field_name} must be a non-empty relative path")
    raw = value.strip().replace("\\", "/")
    if "\x00" in raw or raw.startswith("~") or raw.lower().startswith("file:"):
        raise WorkspaceStateError(f"{field_name} contains an unsafe path form")
    windows = PureWindowsPath(raw)
    if raw.startswith("/") or windows.is_absolute() or windows.drive:
        raise WorkspaceStateError(f"{field_name} must not be absolute: {value!r}")
    parts = PurePosixPath(raw).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise WorkspaceStateError(f"{field_name} must not contain '.', '..', or empty path parts")
    normalized = "/".join(parts)
    if normalized != raw:
        raise WorkspaceStateError(f"{field_name} is not normalized: {value!r}")
    return normalized


@dataclass(frozen=True)
class WorkspaceIdentity:
    """Stable logical identity plus the one explicit local workspace root."""

    workspace_id: str
    root: Path
    root_kind: WorkspaceRootKind = WorkspaceRootKind.SYNTHETIC_FIXTURE
    synthetic_marker: str = ".seraph-synthetic-workspace"

    def __post_init__(self) -> None:
        workspace_id = str(self.workspace_id or "").strip()
        if (
            not workspace_id
            or workspace_id in {".", ".."}
            or "/" in workspace_id
            or "\\" in workspace_id
            or len(workspace_id) > 64
            or not workspace_id.islower()
            or not (workspace_id.startswith("synthetic-") or workspace_id.startswith("workspace-"))
            or any(
                part in {"secret", "key", "token", "password", "credential", "private"}
                for part in workspace_id.split("-")
            )
        ):
            raise WorkspaceStateError("workspace_id must be a non-secret workspace/synthetic slug")
        root = Path(self.root)
        if not root.is_absolute():
            raise WorkspaceStateError("workspace root must be absolute")
        try:
            root_kind = WorkspaceRootKind(self.root_kind)
        except (TypeError, ValueError) as exc:
            raise WorkspaceStateError(f"unknown workspace root kind: {self.root_kind!r}") from exc
        marker = _normalize_relative_path(self.synthetic_marker, field_name="synthetic_marker")
        if "/" in marker:
            raise WorkspaceStateError("synthetic_marker must be a single path component")
        object.__setattr__(self, "workspace_id", workspace_id)
        object.__setattr__(self, "root", root)
        object.__setattr__(self, "root_kind", root_kind)
        object.__setattr__(self, "synthetic_marker", marker)


@dataclass(frozen=True)
class WorkspacePathSpec:
    """A relative path owned by one explicit workspace state class."""

    logical_path: str
    state_class: WorkspaceStateClass
    # Requiredness is used for secret/recovery material and for canonical
    # operator preferences that exist only after the operator first saves
    # them. Production integrations may declare optional credentials without
    # weakening the fail-closed rule for recovery keys and other required
    # secrets; an optional canonical file is archived when present and its
    # absence (for example in an older archive) is not an error.
    required: bool = True

    def __post_init__(self) -> None:
        logical_path = _normalize_relative_path(self.logical_path, field_name="logical_path")
        try:
            state_class = WorkspaceStateClass(self.state_class)
        except (TypeError, ValueError) as exc:
            raise WorkspaceStateError(f"unknown workspace state class: {self.state_class!r}") from exc
        if state_class is WorkspaceStateClass.EXTERNAL_REFERENCE:
            raise WorkspaceStateError("external-reference state must use ExternalReferenceSpec, not a local path")
        if not isinstance(self.required, bool):
            raise WorkspaceStateError("workspace path requiredness must be boolean")
        if not self.required and state_class is WorkspaceStateClass.SECRET_RECOVERY:
            raise WorkspaceStateError(
                "recovery secrets cannot be declared optional"
            )
        object.__setattr__(self, "logical_path", logical_path)
        object.__setattr__(self, "state_class", state_class)
        object.__setattr__(self, "required", self.required)


@dataclass(frozen=True)
class ExternalReferenceSpec:
    """A logical external root; the registry never resolves its host path."""

    reference_id: str
    policy: ExternalReferencePolicy | str

    def __post_init__(self) -> None:
        reference_id = str(self.reference_id or "").strip()
        if (
            not reference_id
            or reference_id in {".", ".."}
            or "\x00" in reference_id
            or "/" in reference_id
            or "\\" in reference_id
            or len(reference_id) > 64
            or not reference_id.islower()
            or any(
                part in {"secret", "key", "token", "password", "credential", "private"}
                for part in reference_id.split("-")
            )
        ):
            raise WorkspaceStateError("external reference id must be a non-secret logical slug")
        try:
            policy = ExternalReferencePolicy(self.policy)
        except (TypeError, ValueError) as exc:
            raise WorkspaceStateError("external reference policy must be a declared non-secret policy") from exc
        object.__setattr__(self, "reference_id", reference_id)
        object.__setattr__(self, "policy", policy)


@dataclass(frozen=True)
class WorkspaceDatabaseObjectSpec:
    """Typed ownership and redaction contract for one SQLite schema object."""

    name: str
    object_type: str
    state_class: WorkspaceStateClass
    redaction_policy: str = "metadata-only"

    def __post_init__(self) -> None:
        name = str(self.name or "").strip()
        object_type = str(self.object_type or "").strip().lower()
        try:
            state_class = WorkspaceStateClass(self.state_class)
        except (TypeError, ValueError) as exc:
            raise WorkspaceStateError(f"unknown database state class: {self.state_class!r}") from exc
        if (
            not name
            or "\x00" in name
            or "." in name
            or "/" in name
            or "\\" in name
            or not name.isidentifier()
        ):
            raise WorkspaceStateError("database object names must be plain identifiers")
        if object_type not in {"table", "index", "trigger", "view"}:
            raise WorkspaceStateError(f"unsupported database object type: {object_type!r}")
        if state_class is WorkspaceStateClass.EXTERNAL_REFERENCE:
            raise WorkspaceStateError("database objects cannot own external-reference state")
        if self.redaction_policy != "metadata-only":
            raise WorkspaceStateError("database inventory only supports metadata-only redaction")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "object_type", object_type)
        object.__setattr__(self, "state_class", state_class)
        object.__setattr__(self, "redaction_policy", "metadata-only")


@dataclass(frozen=True)
class WorkspaceConfig:
    """Explicit inventory configuration; no implicit workspace roots exist.

    The four inventory limits are part of the caller-supplied contract.  They
    bound filesystem enumeration and regular-file hashing for both synthetic
    and production roots; secret/recovery entries are still metadata-only.
    """

    identity: WorkspaceIdentity
    declared_paths: tuple[WorkspacePathSpec, ...]
    database_path: str = "seraph.db"
    workspace_version: int = 1
    external_references: tuple[ExternalReferenceSpec, ...] = ()
    expected_database_objects: tuple[WorkspaceDatabaseObjectSpec, ...] = ()
    max_entries: int = DEFAULT_MAX_INVENTORY_ENTRIES
    max_depth: int = DEFAULT_MAX_INVENTORY_DEPTH
    max_total_bytes: int = DEFAULT_MAX_INVENTORY_TOTAL_BYTES
    max_file_bytes: int = DEFAULT_MAX_INVENTORY_FILE_BYTES
    # Declared top-level files whose writer stages atomically through
    # ``.<name>.<pid>.tmp`` beside them. A staging file left by a crash
    # mid-write is cache state: never archived, read-only to agents, and it
    # never blocks an inventory or backup as an unknown path.
    atomic_staging_targets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        declared_paths = tuple(self.declared_paths)
        if not declared_paths:
            raise WorkspaceStateError("workspace configuration must declare at least one path")
        if any(not isinstance(item, WorkspacePathSpec) for item in declared_paths):
            raise WorkspaceStateError("declared_paths must contain WorkspacePathSpec values")
        database_path = _normalize_relative_path(self.database_path, field_name="database_path")
        if not isinstance(self.workspace_version, int) or self.workspace_version < 1:
            raise WorkspaceStateError("workspace_version must be a positive integer")
        max_entries = _positive_inventory_limit(self.max_entries, field_name="max_entries")
        max_depth = _positive_inventory_limit(self.max_depth, field_name="max_depth")
        max_total_bytes = _positive_inventory_limit(
            self.max_total_bytes,
            field_name="max_total_bytes",
        )
        max_file_bytes = _positive_inventory_limit(
            self.max_file_bytes,
            field_name="max_file_bytes",
        )
        names = [item.logical_path for item in declared_paths]
        if len(names) != len(set(names)):
            raise AmbiguousWorkspaceRootsError("duplicate workspace path classifications")
        for index, left in enumerate(declared_paths):
            for right in declared_paths[index + 1 :]:
                if left.logical_path.startswith(f"{right.logical_path}/") or right.logical_path.startswith(
                    f"{left.logical_path}/"
                ):
                    raise AmbiguousWorkspaceRootsError(
                        f"overlapping workspace roots are ambiguous: {left.logical_path!r} and {right.logical_path!r}"
                    )
        owners = [
            item
            for item in declared_paths
            if database_path == item.logical_path or database_path.startswith(f"{item.logical_path}/")
        ]
        if len(owners) != 1 or owners[0].state_class is not WorkspaceStateClass.CANONICAL:
            raise AmbiguousWorkspaceRootsError("database_path must be covered by exactly one canonical path")
        external_references = tuple(self.external_references)
        if any(not isinstance(item, ExternalReferenceSpec) for item in external_references):
            raise WorkspaceStateError("external_references must contain ExternalReferenceSpec values")
        reference_ids = [item.reference_id for item in external_references]
        if len(reference_ids) != len(set(reference_ids)):
            raise AmbiguousWorkspaceRootsError("duplicate external reference ids")
        expected_objects = tuple(self.expected_database_objects)
        if any(not isinstance(item, WorkspaceDatabaseObjectSpec) for item in expected_objects):
            raise WorkspaceStateError("expected_database_objects must contain typed object specifications")
        expected_names = [item.name for item in expected_objects]
        if len(expected_names) != len(set(expected_names)):
            raise AmbiguousWorkspaceRootsError("duplicate expected database object names")
        staging_targets = tuple(self.atomic_staging_targets)
        top_level_files = {item.logical_path for item in declared_paths if "/" not in item.logical_path}
        if any(not isinstance(item, str) or item not in top_level_files for item in staging_targets):
            raise WorkspaceStateError("atomic_staging_targets must name declared top-level paths")
        if len(staging_targets) != len(set(staging_targets)):
            raise AmbiguousWorkspaceRootsError("duplicate atomic staging targets")
        object.__setattr__(self, "declared_paths", declared_paths)
        object.__setattr__(self, "atomic_staging_targets", staging_targets)
        object.__setattr__(self, "database_path", database_path)
        object.__setattr__(self, "external_references", external_references)
        object.__setattr__(self, "expected_database_objects", expected_objects)
        object.__setattr__(self, "max_entries", max_entries)
        object.__setattr__(self, "max_depth", max_depth)
        object.__setattr__(self, "max_total_bytes", max_total_bytes)
        object.__setattr__(self, "max_file_bytes", max_file_bytes)


def _atomic_staging_target(logical_path: str) -> str | None:
    """The target of a top-level ``.<name>.<pid>.tmp`` staging file, else None."""
    if "/" in logical_path or not logical_path.startswith(".") or not logical_path.endswith(".tmp"):
        return None
    name, _, pid = logical_path[1:-len(".tmp")].rpartition(".")
    if not name or not pid.isascii() or not pid.isdigit():
        return None
    return name


@dataclass(frozen=True)
class _Entry:
    logical_path: str
    path: Path
    state_class: WorkspaceStateClass
    required: bool
    file_type: str
    mode: int
    size_bytes: int
    sha256: str
    digest_scope: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "logical_path": self.logical_path,
            "state_class": self.state_class.value,
            "state_role": _STATE_CLASS_ROLES[self.state_class.value],
            "required": self.required,
            "file_type": self.file_type,
            "mode": self.mode,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "digest_scope": self.digest_scope,
        }


class WorkspaceStateRegistry:
    """Build a deterministic, redacted manifest from an explicit config."""

    manifest_version = 1

    def __init__(self, config: WorkspaceConfig):
        if not isinstance(config, WorkspaceConfig):
            raise WorkspaceStateError("registry requires a WorkspaceConfig")
        self.config = config

    def _inventory_limits_payload(self) -> dict[str, int]:
        """Return the explicit limits without exposing the workspace root."""
        return {
            "max_entries": self.config.max_entries,
            "max_depth": self.config.max_depth,
            "max_total_bytes": self.config.max_total_bytes,
            "max_file_bytes": self.config.max_file_bytes,
        }

    def build_manifest(self) -> dict[str, Any]:
        root = self._validated_root()
        self._assert_within_root(root, root / self.config.database_path, self.config.database_path)
        missing_declared_paths: list[str] = []
        entries = self._inventory_entries(root, missing_declared_paths=missing_declared_paths)
        sqlite = self._sqlite_inventory(root / self.config.database_path)
        entry_dicts = [entry.as_dict() for entry in entries]
        state_counts = Counter(entry.state_class.value for entry in entries)
        file_type_counts = Counter(entry.file_type for entry in entries)
        missing_declared_paths.sort()
        inventory_status = "degraded" if missing_declared_paths else "ready"
        body: dict[str, Any] = {
            "manifest_version": self.manifest_version,
            "workspace_version": self.config.workspace_version,
            "workspace_id": self.config.identity.workspace_id,
            "root_kind": self.config.identity.root_kind.value,
            "inventory_limits": self._inventory_limits_payload(),
            "inventory": {
                "status": inventory_status,
                "missing_declared_paths": missing_declared_paths,
                "state_roles": dict(sorted(_STATE_CLASS_ROLES.items())),
                "required_secret_paths": sorted(
                    spec.logical_path
                    for spec in self.config.declared_paths
                    if spec.required
                    and spec.state_class
                    in {WorkspaceStateClass.SECRET, WorkspaceStateClass.SECRET_RECOVERY}
                ),
                "optional_secret_paths": sorted(
                    spec.logical_path
                    for spec in self.config.declared_paths
                    if not spec.required
                    and spec.state_class
                    in {WorkspaceStateClass.SECRET, WorkspaceStateClass.SECRET_RECOVERY}
                ),
            },
            "database": sqlite,
            "counts": {
                "entries": len(entries),
                "files": sum(entry.file_type in {"file", "sqlite"} for entry in entries),
                "directories": sum(entry.file_type == "directory" for entry in entries),
                "external_references": len(self.config.external_references),
                "missing_declared_paths": len(missing_declared_paths),
                "by_state_class": dict(sorted(state_counts.items())),
                "by_file_type": dict(sorted(file_type_counts.items())),
            },
            "entries": entry_dicts,
            "external_references": [
                {
                    "reference_id": item.reference_id,
                    "state_class": WorkspaceStateClass.EXTERNAL_REFERENCE.value,
                    "policy": item.policy.value,
                }
                for item in sorted(self.config.external_references, key=lambda value: value.reference_id)
            ],
        }
        return {**body, "manifest_sha256": _sha256_json(body)}

    def build_inventory_receipt(self) -> dict[str, Any]:
        """Return a redacted, operator-readable production inventory receipt.

        ``build_manifest`` intentionally raises on an unsafe or incomplete
        inventory so callers that need strict behavior can stop immediately.
        Operator surfaces often need a bounded status instead.  This method
        converts those failures into a stable blocked receipt without exposing
        the host root, exception text, or any file contents.
        """
        identity = self.config.identity
        base: dict[str, Any] = {
            "schema_version": "seraph.workspace.inventory.v1",
            "workspace_id": identity.workspace_id,
            "root_kind": identity.root_kind.value,
            "status": "blocked",
            "operator_status": "workspace_inventory_blocked",
            "manifest": None,
            "manifest_sha256": None,
            "missing_declared_paths": [],
            "inventory_limits": self._inventory_limits_payload(),
            "limit_breach": None,
            "required_secret_paths": sorted(
                spec.logical_path
                for spec in self.config.declared_paths
                if spec.required
                and spec.state_class
                in {WorkspaceStateClass.SECRET, WorkspaceStateClass.SECRET_RECOVERY}
            ),
            "optional_secret_paths": sorted(
                spec.logical_path
                for spec in self.config.declared_paths
                if not spec.required
                and spec.state_class
                in {WorkspaceStateClass.SECRET, WorkspaceStateClass.SECRET_RECOVERY}
            ),
            "degraded_reasons": [],
            "blocked_reasons": [],
            "secret_values_included": False,
        }
        try:
            manifest = self.build_manifest()
        except WorkspaceStateError as exc:
            reason = _inventory_failure_reason(exc)
            if isinstance(exc, WorkspaceInventoryLimitError):
                base["limit_breach"] = exc.as_receipt()
            base["blocked_reasons"] = [reason]
            base["reason_code"] = reason
            base["receipt_id"] = _inventory_receipt_id(
                identity.workspace_id,
                identity.root_kind.value,
                "blocked",
                [reason],
            )
            return base

        inventory = manifest.get("inventory")
        if not isinstance(inventory, dict):
            # This branch is defensive; manifests produced by this class
            # always include the inventory envelope.
            reason = "inventory_envelope_missing"
            base["blocked_reasons"] = [reason]
            base["reason_code"] = reason
            base["receipt_id"] = _inventory_receipt_id(
                identity.workspace_id,
                identity.root_kind.value,
                "blocked",
                [reason],
            )
            return base

        status = str(inventory.get("status") or "blocked")
        if status not in {"ready", "degraded"}:
            status = "blocked"
        missing = inventory.get("missing_declared_paths")
        missing_paths = sorted(
            item for item in (missing if isinstance(missing, list) else []) if isinstance(item, str)
        )
        degraded_reasons = ["declared_paths_missing"] if missing_paths else []
        required_secret_paths = inventory.get("required_secret_paths")
        optional_secret_paths = inventory.get("optional_secret_paths")
        base.update(
            {
                "status": status,
                "operator_status": f"workspace_inventory_{status}",
                "manifest": manifest,
                "manifest_sha256": manifest.get("manifest_sha256"),
                "missing_declared_paths": missing_paths,
                "required_secret_paths": sorted(
                    item
                    for item in (required_secret_paths if isinstance(required_secret_paths, list) else [])
                    if isinstance(item, str)
                ),
                "optional_secret_paths": sorted(
                    item
                    for item in (optional_secret_paths if isinstance(optional_secret_paths, list) else [])
                    if isinstance(item, str)
                ),
                "degraded_reasons": degraded_reasons,
                "blocked_reasons": [],
                "reason_code": degraded_reasons[0] if degraded_reasons else None,
                "receipt_id": _inventory_receipt_id(
                    identity.workspace_id,
                    identity.root_kind.value,
                    status,
                    missing_paths,
                ),
            }
        )
        return base

    def build_manifest_json(self) -> str:
        """Return canonical JSON without host paths or file contents."""
        return _canonical_json(self.build_manifest())

    def classify_path(self, logical_path: str) -> WorkspaceStateClass:
        """Classify one declared logical path without reading its contents.

        Runtime persistence callers use this method to bind their path to the
        same registry as inventory.  Unknown paths fail closed; callers that
        need a full inventory should use :meth:`build_manifest`, which also
        verifies the synthetic fixture marker and entry types.
        """
        normalized = _normalize_relative_path(logical_path, field_name="logical_path")
        return self._declared_state_class(normalized)

    def path_spec(self, logical_path: str) -> WorkspacePathSpec:
        """Return the explicit declaration that owns one logical path.

        Lifecycle and persistence callers use this to consume the same
        requiredness and state-class contract as inventory without duplicating
        declaration matching rules.
        """
        normalized = _normalize_relative_path(logical_path, field_name="logical_path")
        return self._declared_spec(normalized)

    def agent_workspace_access(self, logical_path: str) -> AgentWorkspaceAccess:
        """Return the access agent file tools may take on one logical path.

        Secret classes, the database and its sidecars, and declared paths
        that may carry inline credentials are denied outright.  Other
        runtime-owned state (derived, cache, and canonical settings with an
        owning API) is read-only.  Operator content roots, disposable scratch
        space, and undeclared project files stay read/write.  A path the
        registry cannot classify deterministically is denied.

        Workspace roots may live on case- or normalization-insensitive
        filesystems (APFS, NTFS), so the NFC-normalised, casefolded spelling
        of a protected path is held to the protected path's access.
        """
        try:
            normalized = _normalize_relative_path(logical_path, field_name="logical_path")
        except WorkspaceStateError:
            return AgentWorkspaceAccess.DENIED
        folded = unicodedata.normalize("NFC", normalized).casefold()
        return _strictest_agent_access(self._agent_access_for(candidate) for candidate in {normalized, folded})

    def agent_protected_paths(self) -> tuple[tuple[str, AgentWorkspaceAccess], ...]:
        """Return each declared logical path agents may not freely write."""
        candidates = {
            *(spec.logical_path for spec in self.config.declared_paths),
            *_AGENT_DENIED_RUNTIME_PATHS,
            *_AGENT_READ_ONLY_RUNTIME_PATHS,
        }
        protected = (
            (logical_path, self.agent_workspace_access(logical_path)) for logical_path in sorted(candidates)
        )
        return tuple(item for item in protected if item[1] is not AgentWorkspaceAccess.READ_WRITE)

    def _agent_access_for(self, logical_path: str) -> AgentWorkspaceAccess:
        if _is_under_any(logical_path, _AGENT_DENIED_RUNTIME_PATHS):
            return AgentWorkspaceAccess.DENIED
        try:
            spec = self._declared_spec(logical_path)
        except UnknownWorkspacePathError:
            return self._undeclared_agent_access(logical_path)
        except WorkspaceStateError:
            return AgentWorkspaceAccess.DENIED
        state_class = spec.state_class
        if state_class in {WorkspaceStateClass.SECRET, WorkspaceStateClass.SECRET_RECOVERY} or (
            spec.logical_path in self._database_files()
        ):
            return AgentWorkspaceAccess.DENIED
        if (
            state_class in {WorkspaceStateClass.DERIVED, WorkspaceStateClass.CACHE}
            or _is_under_any(logical_path, _AGENT_READ_ONLY_RUNTIME_PATHS)
            or logical_path.startswith(_AGENT_RUNTIME_NAME_PREFIX)
        ):
            return AgentWorkspaceAccess.READ_ONLY
        if state_class in {WorkspaceStateClass.CANONICAL, WorkspaceStateClass.DISPOSABLE}:
            return AgentWorkspaceAccess.READ_WRITE
        return AgentWorkspaceAccess.DENIED

    def _database_files(self) -> set[str]:
        database_path = self.config.database_path
        return {database_path, *(f"{database_path}{suffix}" for suffix in _DATABASE_SIDECAR_SUFFIXES)}

    def _undeclared_agent_access(self, logical_path: str) -> AgentWorkspaceAccess:
        """Undeclared paths are project files unless they sit in runtime space.

        Runtime writers outside the declarations (lock files, runtime state
        directories) are read-only.  A top-level copy of secret or database
        state, such as ``seraph.db.bak`` or ``.vault-key.old``, is denied.
        """
        if _is_under_any(logical_path, _AGENT_READ_ONLY_RUNTIME_PATHS):
            return AgentWorkspaceAccess.READ_ONLY
        top_level = logical_path.split("/", 1)[0]
        protected_names = self._database_files() | {
            spec.logical_path
            for spec in self.config.declared_paths
            if spec.state_class in {WorkspaceStateClass.SECRET, WorkspaceStateClass.SECRET_RECOVERY}
        }
        if any(top_level.startswith(name) for name in protected_names):
            return AgentWorkspaceAccess.DENIED
        if top_level.startswith(_AGENT_RUNTIME_NAME_PREFIX):
            return AgentWorkspaceAccess.READ_ONLY
        return AgentWorkspaceAccess.READ_WRITE

    def _validated_root(self) -> Path:
        root = self.config.identity.root
        try:
            root_stat = root.lstat()
        except OSError as exc:
            raise WorkspaceStateError("workspace root is not readable") from exc
        if stat.S_ISLNK(root_stat.st_mode):
            raise UnsupportedWorkspaceEntryError("workspace root must not be a symlink")
        if not stat.S_ISDIR(root_stat.st_mode):
            raise WorkspaceStateError("workspace root must be a directory")
        self._assert_no_symlink_components(root)
        try:
            resolved_root = root.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceStateError("workspace root cannot be resolved") from exc
        if self.config.identity.root_kind is WorkspaceRootKind.SYNTHETIC_FIXTURE:
            marker = resolved_root / self.config.identity.synthetic_marker
            try:
                marker_stat = marker.lstat()
            except OSError as exc:
                raise WorkspaceStateError("synthetic workspace marker is missing") from exc
            if stat.S_ISLNK(marker_stat.st_mode) or not stat.S_ISREG(marker_stat.st_mode):
                raise UnsupportedWorkspaceEntryError("synthetic workspace marker must be a regular file")
            try:
                if marker.read_bytes() != b"seraph-synthetic-workspace-v1\n":
                    raise WorkspaceStateError("synthetic workspace marker is invalid")
            except OSError as exc:
                raise WorkspaceStateError("synthetic workspace marker is not readable") from exc
        elif self.config.identity.root_kind is not WorkspaceRootKind.PRODUCTION:
            # WorkspaceIdentity currently validates the enum, but keep this
            # guard at the inventory boundary if another enum value is added.
            raise WorkspaceStateError("workspace root kind is not supported")
        return resolved_root

    @staticmethod
    def _assert_no_symlink_components(path: Path) -> None:
        current = Path(path.anchor)
        for component in path.parts[1:]:
            current /= component
            try:
                if stat.S_ISLNK(current.lstat().st_mode):
                    raise UnsupportedWorkspaceEntryError("workspace root has a symlinked parent")
            except FileNotFoundError as exc:
                raise WorkspaceStateError("workspace root is not readable") from exc

    def _inventory_entries(
        self,
        root: Path,
        *,
        missing_declared_paths: list[str] | None = None,
    ) -> list[_Entry]:
        for spec in self.config.declared_paths:
            candidate = root / spec.logical_path
            self._assert_within_root(root, candidate, spec.logical_path)
            try:
                candidate_stat = candidate.lstat()
            except FileNotFoundError as exc:
                if not spec.required:
                    # Optional state (written only on first use) is neither
                    # missing nor degraded when absent, on any root kind.
                    continue
                if (
                    self.config.identity.root_kind is WorkspaceRootKind.PRODUCTION
                    and missing_declared_paths is not None
                ):
                    if spec.state_class in {
                        WorkspaceStateClass.SECRET,
                        WorkspaceStateClass.SECRET_RECOVERY,
                    }:
                        if not secret_file_required(spec):
                            continue
                        raise WorkspaceStateError(
                            f"required secret workspace path is missing: {spec.logical_path}"
                        ) from exc
                    missing_declared_paths.append(spec.logical_path)
                    continue
                raise WorkspaceStateError(f"declared workspace path is missing: {spec.logical_path}") from exc
            except OSError as exc:
                raise WorkspaceStateError(f"declared workspace path is missing: {spec.logical_path}") from exc
            if stat.S_ISLNK(candidate_stat.st_mode):
                raise UnsupportedWorkspaceEntryError(f"declared path must not be a symlink: {spec.logical_path}")

        entries: list[_Entry] = []
        total_bytes = [0]
        self._walk(root, root, entries, total_bytes=total_bytes)
        entries.sort(key=lambda entry: entry.logical_path)
        return entries

    def _walk(
        self,
        root: Path,
        current: Path,
        entries: list[_Entry],
        *,
        total_bytes: list[int],
    ) -> None:
        try:
            current_stat = current.lstat()
        except OSError as exc:
            raise WorkspaceStateError("workspace entry is not readable") from exc
        if stat.S_ISLNK(current_stat.st_mode):
            raise UnsupportedWorkspaceEntryError("symlink entries are not allowed")
        relative = current.relative_to(root)
        logical_path = "" if relative == Path(".") else relative.as_posix()
        if "\\" in logical_path:
            raise UnarchivableNameError(logical_path, "workspace paths containing backslashes are ambiguous")
        if logical_path:
            self._check_depth(logical_path)

        if stat.S_ISDIR(current_stat.st_mode):
            if logical_path:
                self._reserve_entry(entries, logical_path)
                state_class = self._classify(root, logical_path)
                entries.append(
                    self._make_entry(
                        logical_path,
                        current,
                        state_class,
                        file_type="directory",
                        mode=stat.S_IMODE(current_stat.st_mode),
                        size_bytes=0,
                        total_bytes=total_bytes,
                    )
                )
            if logical_path in (*REBUILT_DIRECTORIES, *_UNARCHIVED_DIRECTORIES) and self.config.identity.root_kind is WorkspaceRootKind.PRODUCTION:
                return
            children = self._bounded_children(current, logical_path, entries)
            for child in children:
                try:
                    if stat.S_ISLNK(child.lstat().st_mode):
                        raise UnsupportedWorkspaceEntryError("symlink entries are not allowed")
                except OSError as exc:
                    raise WorkspaceStateError("workspace entry is not readable") from exc
                self._assert_within_root(root, child, child.name)
                self._walk(root, child, entries, total_bytes=total_bytes)
            return

        if not stat.S_ISREG(current_stat.st_mode):
            raise UnsupportedWorkspaceEntryError(f"unsupported workspace entry type: {logical_path}")
        self._reserve_entry(entries, logical_path)
        self._account_file_size(total_bytes, current_stat.st_size, logical_path)
        state_class = self._classify(root, logical_path)
        entries.append(
            self._make_entry(
                logical_path,
                current,
                state_class,
                file_type="sqlite" if logical_path == self.config.database_path else "file",
                mode=stat.S_IMODE(current_stat.st_mode),
                size_bytes=current_stat.st_size,
                total_bytes=total_bytes,
            )
        )

    def _reserve_entry(self, entries: list[_Entry], logical_path: str) -> None:
        observed = len(entries) + 1
        if observed > self.config.max_entries:
            raise WorkspaceInventoryLimitError(
                "max_entries",
                self.config.max_entries,
                observed,
            )

    def _check_depth(self, logical_path: str) -> None:
        observed = len(PurePosixPath(logical_path).parts)
        if observed > self.config.max_depth:
            raise WorkspaceInventoryLimitError(
                "max_depth",
                self.config.max_depth,
                observed,
            )

    def _bounded_children(
        self,
        current: Path,
        logical_path: str,
        entries: list[_Entry],
    ) -> list[Path]:
        remaining = self.config.max_entries - len(entries)
        if remaining < 0:
            raise WorkspaceInventoryLimitError(
                "max_entries",
                self.config.max_entries,
                len(entries),
            )
        children: list[Path] = []
        try:
            for child in current.iterdir():
                children.append(child)
                if len(children) > remaining:
                    raise WorkspaceInventoryLimitError(
                        "max_entries",
                        self.config.max_entries,
                        len(entries) + len(children),
                    )
        except WorkspaceInventoryLimitError:
            raise
        except OSError as exc:
            raise WorkspaceStateError(
                f"workspace directory is not readable: {logical_path}"
            ) from exc
        return sorted(children, key=lambda child: child.name)

    def _account_file_size(
        self,
        total_bytes: list[int],
        size_bytes: int,
        logical_path: str,
    ) -> None:
        if size_bytes < 0:
            raise WorkspaceStateError(f"workspace file size is invalid: {logical_path}")
        if size_bytes > self.config.max_file_bytes:
            raise WorkspaceInventoryLimitError(
                "max_file_bytes",
                self.config.max_file_bytes,
                size_bytes,
            )
        observed_total = total_bytes[0] + size_bytes
        if observed_total > self.config.max_total_bytes:
            raise WorkspaceInventoryLimitError(
                "max_total_bytes",
                self.config.max_total_bytes,
                observed_total,
            )
        total_bytes[0] = observed_total

    def _classify(self, root: Path, logical_path: str) -> WorkspaceStateClass:
        try:
            return self.classify_path(logical_path)
        except UnknownWorkspacePathError:
            pass

        # Preserve the more useful writable-path detail for full fixture
        # inventories while keeping the public classifier deterministic.
        try:
            mode = stat.S_IMODE((root / logical_path).lstat().st_mode)
        except OSError as exc:
            raise UnknownWorkspacePathError(f"unknown workspace path: {logical_path}",
                                            logical_path=logical_path) from exc
        writable = bool(mode & 0o222)
        qualifier = "unknown writable" if writable else "unknown"
        raise UnknownWorkspacePathError(f"{qualifier} workspace path: {logical_path}", logical_path=logical_path)

    def _declared_state_class(self, logical_path: str) -> WorkspaceStateClass:
        return self._declared_spec(logical_path).state_class

    def _declared_spec(self, logical_path: str) -> WorkspacePathSpec:
        direct = [
            spec
            for spec in self.config.declared_paths
            if logical_path == spec.logical_path or logical_path.startswith(f"{spec.logical_path}/")
        ]
        if direct:
            classes = {spec.state_class for spec in direct}
            if len(classes) != 1:
                raise AmbiguousWorkspaceRootsError(f"workspace path has multiple owners: {logical_path}")
            return direct[0]

        descendants = [
            spec
            for spec in self.config.declared_paths
            if spec.logical_path.startswith(f"{logical_path}/")
        ]
        if descendants:
            classes = {spec.state_class for spec in descendants}
            if len(classes) != 1:
                raise AmbiguousWorkspaceRootsError(f"workspace directory has multiple owners: {logical_path}")
            return descendants[0]
        if _atomic_staging_target(logical_path) in self.config.atomic_staging_targets:
            return WorkspacePathSpec(logical_path, WorkspaceStateClass.CACHE, required=False)
        raise UnknownWorkspacePathError(f"unknown workspace path: {logical_path}", logical_path=logical_path)

    def _make_entry(
        self,
        logical_path: str,
        path: Path,
        state_class: WorkspaceStateClass,
        *,
        file_type: str,
        mode: int,
        size_bytes: int,
        total_bytes: list[int],
    ) -> _Entry:
        if (
            file_type in {"directory", "sqlite"}
            or state_class in {WorkspaceStateClass.SECRET_RECOVERY, WorkspaceStateClass.SECRET}
        ):
            digest_scope = "redacted_metadata"
            sha256 = _sha256_json(
                {
                    "logical_path": logical_path,
                    "state_class": state_class.value,
                    "file_type": file_type,
                    "mode": mode,
                    "size_bytes": size_bytes,
                }
            )
        else:
            digest_scope = "content"
            sha256 = self._hash_file(
                path,
                expected_size=size_bytes,
                total_bytes=total_bytes,
            )
        return _Entry(
            logical_path=logical_path,
            path=path,
            state_class=state_class,
            required=self._declared_spec(logical_path).required,
            file_type=file_type,
            mode=mode,
            size_bytes=size_bytes,
            sha256=sha256,
            digest_scope=digest_scope,
        )

    def _hash_file(
        self,
        path: Path,
        *,
        expected_size: int,
        total_bytes: list[int],
    ) -> str:
        digest = hashlib.sha256()
        try:
            descriptor = os.open(
                path,
                os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
            )
            descriptor_stat = os.fstat(descriptor)
            if not stat.S_ISREG(descriptor_stat.st_mode):
                os.close(descriptor)
                raise UnsupportedWorkspaceEntryError("workspace file changed to a non-regular entry")
            if descriptor_stat.st_size > self.config.max_file_bytes:
                os.close(descriptor)
                raise WorkspaceInventoryLimitError(
                    "max_file_bytes",
                    self.config.max_file_bytes,
                    descriptor_stat.st_size,
                )
            bytes_read = 0
            extra_bytes_accounted = 0
            with os.fdopen(descriptor, "rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    bytes_read += len(chunk)
                    if bytes_read > self.config.max_file_bytes:
                        raise WorkspaceInventoryLimitError(
                            "max_file_bytes",
                            self.config.max_file_bytes,
                            bytes_read,
                        )
                    extra_bytes = max(0, bytes_read - expected_size)
                    if extra_bytes > extra_bytes_accounted:
                        delta = extra_bytes - extra_bytes_accounted
                        observed_total = total_bytes[0] + delta
                        if observed_total > self.config.max_total_bytes:
                            raise WorkspaceInventoryLimitError(
                                "max_total_bytes",
                                self.config.max_total_bytes,
                                observed_total,
                            )
                        total_bytes[0] = observed_total
                        extra_bytes_accounted = extra_bytes
                    digest.update(chunk)
        except WorkspaceStateError:
            raise
        except (OSError, ValueError) as exc:
            raise WorkspaceStateError("workspace file is not readable") from exc
        return digest.hexdigest()

    @staticmethod
    def _assert_within_root(root: Path, candidate: Path, logical_path: str) -> None:
        try:
            resolved = candidate.resolve(strict=False)
            resolved.relative_to(root)
        except (OSError, ValueError) as exc:
            raise WorkspaceStateError(f"workspace path escapes root: {logical_path}") from exc

    def _sqlite_inventory(self, database_path: Path) -> dict[str, Any]:
        if not database_path.is_file() or database_path.is_symlink():
            raise WorkspaceStateError("database_path must be a regular, non-symlink file")
        uri = f"file:{quote(str(database_path), safe='/')}?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as exc:
            raise WorkspaceStateError("database_path is not a readable SQLite database") from exc
        try:
            objects = connection.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%' "
                "AND type IN ('table', 'index', 'trigger', 'view') "
                "ORDER BY type, name LIMIT ?",
                (self.config.max_entries + 1,),
            ).fetchall()
            if len(objects) > self.config.max_entries:
                raise WorkspaceInventoryLimitError(
                    "max_entries",
                    self.config.max_entries,
                    len(objects),
                )
            actual_objects = {(str(row[0]), str(row[1])) for row in objects}
            expected_by_name = {
                spec.name: spec for spec in self.config.expected_database_objects
            }
            expected_names = set(expected_by_name)
            actual_names = {name for _, name in actual_objects}
            if expected_by_name:
                unknown_objects = sorted(actual_names - expected_names)
                if unknown_objects:
                    raise UnknownWorkspacePathError(
                        "unknown SQLite schema objects: " + ", ".join(unknown_objects)
                    )
                missing_objects = sorted(expected_names - actual_names)
                if missing_objects:
                    raise WorkspaceStateError(
                        "expected SQLite schema objects are missing: " + ", ".join(missing_objects)
                    )
                type_mismatches = sorted(
                    f"{name} (expected {expected_by_name[name].object_type}, found {object_type})"
                    for object_type, name in actual_objects
                    if expected_by_name[name].object_type != object_type
                )
                if type_mismatches:
                    raise WorkspaceStateError(
                        "SQLite schema object type mismatch: " + ", ".join(type_mismatches)
                    )
            schema_objects: list[dict[str, str]] = []
            tables: list[dict[str, Any]] = []
            for object_type, name, table_name, sql in objects:
                object_name = str(name)
                object_type = str(object_type)
                object_spec = expected_by_name.get(object_name)
                if object_spec is None:
                    if self.config.identity.root_kind is not WorkspaceRootKind.PRODUCTION:
                        raise UnknownWorkspacePathError(
                            "unknown SQLite schema objects: " + object_name
                        )
                    # Production schemas evolve with the SQLModel metadata and
                    # migrations.  When no explicit schema contract is
                    # supplied, inventory the schema as metadata and use the
                    # conservative table/trigger versus derived index/view
                    # split.  No row values or SQL definitions are returned.
                    inferred_state = (
                        WorkspaceStateClass.DERIVED
                        if object_type in {"index", "view"}
                        else WorkspaceStateClass.CANONICAL
                    )
                    try:
                        object_spec = WorkspaceDatabaseObjectSpec(
                            object_name,
                            object_type,
                            inferred_state,
                        )
                    except WorkspaceStateError as exc:
                        raise UnknownWorkspacePathError(
                            "unknown SQLite schema objects: " + object_name
                        ) from exc
                object_payload = {
                    "type": object_type,
                    "name": object_name,
                    "table_name": str(table_name or ""),
                    "sql_sha256": _sha256_bytes(str(sql or "").encode("utf-8")),
                    "state_class": object_spec.state_class.value,
                    "redaction_policy": object_spec.redaction_policy,
                }
                schema_objects.append(
                    {
                        "type": object_payload["type"],
                        "name": object_payload["name"],
                        "state_class": object_payload["state_class"],
                        "redaction_policy": object_payload["redaction_policy"],
                        "sha256": _sha256_json(object_payload),
                    }
                )
                if object_type != "table":
                    continue
                columns = connection.execute(
                    f'PRAGMA table_info({self._quote_identifier(object_name)})'
                ).fetchall()
                column_payload = [
                    {
                        "cid": int(row[0]),
                        "name": str(row[1]),
                        "type": str(row[2] or ""),
                        "not_null": int(row[3]),
                        "default_sha256": _sha256_json(row[4]) if row[4] is not None else None,
                        "primary_key_position": int(row[5]),
                    }
                    for row in columns
                ]
                index_payload = []
                for index_row in connection.execute(
                    f"PRAGMA index_list({self._quote_identifier(object_name)})"
                ).fetchall():
                    index_name = str(index_row[1])
                    index_columns = [
                        {
                            "sequence": int(info[0]),
                            "column_number": int(info[1]),
                            "name": str(info[2] or ""),
                        }
                        for info in connection.execute(
                            f"PRAGMA index_info({self._quote_identifier(index_name)})"
                        ).fetchall()
                    ]
                    index_payload.append(
                        {
                            "name": index_name,
                            "unique": int(index_row[2]),
                            "origin": str(index_row[3] or ""),
                            "partial": int(index_row[4]),
                            "columns": index_columns,
                        }
                    )
                index_payload.sort(key=lambda value: value["name"])
                foreign_key_payload = [
                    {
                        "id": int(row[0]),
                        "sequence": int(row[1]),
                        "table": str(row[2]),
                        "from": str(row[3]),
                        "to": str(row[4] or ""),
                        "on_update": str(row[5]),
                        "on_delete": str(row[6]),
                        "match": str(row[7]),
                    }
                    for row in connection.execute(
                        f"PRAGMA foreign_key_list({self._quote_identifier(object_name)})"
                    ).fetchall()
                ]
                row_count = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM {self._quote_identifier(object_name)}"
                    ).fetchone()[0]
                )
                tables.append(
                    {
                        "name": object_name,
                        "state_class": object_spec.state_class.value,
                        "redaction_policy": object_spec.redaction_policy,
                        "row_count": row_count,
                        "schema_fingerprint": _sha256_json(
                            {
                                "definition": object_payload,
                                "columns": column_payload,
                                "indexes": index_payload,
                                "foreign_keys": foreign_key_payload,
                            }
                        ),
                    }
                )
        except sqlite3.Error as exc:
            raise WorkspaceStateError("SQLite schema inventory failed") from exc
        finally:
            connection.close()

        schema_objects.sort(key=lambda item: (item["type"], item["name"]))
        tables.sort(key=lambda item: item["name"])
        binding_present = any(
            item.get("name") == WORK_BOARD_ROUTINE_BINDING_TABLE
            for item in tables
        )
        repair_table_names = {
            REPO_REPAIR_SOURCE_PACKET_TABLE,
            REPO_REPAIR_PROPOSAL_TABLE,
            REPO_REPAIR_EGRESS_CONSENT_TABLE,
        }
        repair_present = {
            name: any(item.get("name") == name for item in tables)
            for name in repair_table_names
        }
        return {
            "logical_path": self.config.database_path,
            "schema_fingerprint": _sha256_json(schema_objects),
            "schema_object_count": len(schema_objects),
            "table_count": len(tables),
            "row_count": sum(table["row_count"] for table in tables),
            "tables": tables,
            "operator_contracts": {
                "work_board_routine_binding": work_board_routine_binding_contract(
                    present=binding_present
                ),
                "procedure_v2_binding": procedure_v2_binding_contract(
                    present=any(
                        item.get("name") == PROCEDURE_V2_BINDING_TABLE
                        for item in tables
                    )
                ),
                "work_board_input_artifact": work_board_input_artifact_contract(
                    present=any(
                        item.get("name") == WORK_BOARD_INPUT_ARTIFACT_TABLE
                        for item in tables
                    )
                ),
                "calendar_prep_receipt": calendar_prep_receipt_contract(
                    present=any(
                        item.get("name") == CALENDAR_PREP_RECEIPT_TABLE
                        for item in tables
                    )
                ),
                "repo_repair": repo_repair_contract(present=repair_present),
                "mail_source": mail_source_contract(
                    present=all(
                        any(item.get("name") == table_name for item in tables)
                        for table_name in (
                            MAIL_LABEL_BINDING_TABLE,
                            MAIL_READ_CONSENT_TABLE,
                            MAIL_MESSAGE_BINDING_TABLE,
                            MAIL_WATCH_STATE_TABLE,
                        )
                    )
                ),
            },
        }

    @staticmethod
    def _quote_identifier(identifier: str) -> str:
        return '"' + identifier.replace('"', '""') + '"'


__all__ = [
    "AgentWorkspaceAccess",
    "AmbiguousWorkspaceRootsError",
    "ExternalReferencePolicy",
    "ExternalReferenceSpec",
    "UnarchivableNameError",
    "UnknownWorkspacePathError",
    "UnsupportedWorkspaceEntryError",
    "WorkspaceConfig",
    "WorkspaceDatabaseObjectSpec",
    "WorkspaceIdentity",
    "WorkspaceInventoryLimitError",
    "WorkspacePathSpec",
    "WorkspaceRootKind",
    "WorkspaceStateClass",
    "WorkspaceStateError",
    "WorkspaceStateRegistry",
    "WORK_BOARD_ROUTINE_BINDING_TABLE",
    "PROCEDURE_V2_BINDING_TABLE",
    "WORK_BOARD_INPUT_ARTIFACT_TABLE",
    "WORK_BOARD_INPUT_ARTIFACT_ROOT",
    "REPO_REPAIR_SOURCE_PACKET_TABLE",
    "REPO_REPAIR_PROPOSAL_TABLE",
    "REPO_REPAIR_EGRESS_CONSENT_TABLE",
    "REPO_REPAIR_SOURCE_ARTIFACT_ROOT",
    "REPO_REPAIR_MODEL_ARTIFACT_ROOT",
    "REPO_REPAIR_PATCH_ARTIFACT_ROOT",
    "DEFAULT_MAX_INVENTORY_ENTRIES",
    "DEFAULT_MAX_INVENTORY_DEPTH",
    "DEFAULT_MAX_INVENTORY_TOTAL_BYTES",
    "DEFAULT_MAX_INVENTORY_FILE_BYTES",
    "AgentAccessIndex",
    "canonical_agent_workspace_access",
    "canonical_workspace_config",
    "canonical_workspace_database_path",
    "canonical_workspace_inventory",
    "canonical_workspace_registry",
    "canonical_workspace_root",
    "canonical_workspace_root_identity",
    "production_workspace_inventory",
    "work_board_routine_binding_contract",
    "procedure_v2_binding_contract",
    "work_board_input_artifact_contract",
    "calendar_prep_receipt_contract",
    "repo_repair_contract",
    "MAIL_LABEL_BINDING_TABLE",
    "MAIL_READ_CONSENT_TABLE",
    "MAIL_MESSAGE_BINDING_TABLE",
    "MAIL_WATCH_STATE_TABLE",
    "MAIL_PRIVATE_ARTIFACT_ROOT",
    "mail_source_contract",
]


# These are the only runtime-owned workspace roots.  The paths are logical
# and deliberately do not include backup or restore-staging siblings: those
# are future lifecycle surfaces and must never become active workspace owners.
_RUNTIME_PATH_SPECS = (
    ("seraph.db", WorkspaceStateClass.CANONICAL),
    ("soul.md", WorkspaceStateClass.CANONICAL),
    ("artifacts", WorkspaceStateClass.CANONICAL),
    ("extensions", WorkspaceStateClass.CANONICAL),
    ("skills", WorkspaceStateClass.CANONICAL),
    ("workflows", WorkspaceStateClass.CANONICAL),
    ("runbooks", WorkspaceStateClass.CANONICAL),
    ("plans", WorkspaceStateClass.CANONICAL),
    ("reports", WorkspaceStateClass.CANONICAL),
    ("notes", WorkspaceStateClass.CANONICAL),
    ("mcp-servers.json", WorkspaceStateClass.CANONICAL),
    ("seraph.plugins.yaml", WorkspaceStateClass.CANONICAL),
    ("stdio-proxies.json", WorkspaceStateClass.CANONICAL),
    ("extensions-state.json", WorkspaceStateClass.CANONICAL),
    ("starter-packs.json", WorkspaceStateClass.CANONICAL),
    ("model-fabric-settings.json", WorkspaceStateClass.CANONICAL),
    ("screen-analysis-settings.json", WorkspaceStateClass.CANONICAL),
    ("background-inference-settings.json", WorkspaceStateClass.CANONICAL),
    # The operator allow-list for agent commands' private network (#1130
    # slice 3): Settings-owned, so agents may read it but never widen it.
    ("agent-network-settings.json", WorkspaceStateClass.CANONICAL),
    # The operator's composition patch layer (ADR-036, #1204), written by hand.
    ("composition.patch.json", WorkspaceStateClass.CANONICAL),
    # Which skills and workflows the operator turned off, and the project views
    # that source watches read (project_source.write_watch_view), #1138.
    ("skills-config.json", WorkspaceStateClass.CANONICAL),
    ("workflows-config.json", WorkspaceStateClass.CANONICAL),
    ("project-watch", WorkspaceStateClass.CANONICAL),
    ("evolution", WorkspaceStateClass.CANONICAL),
    ("blueprints", WorkspaceStateClass.CANONICAL),
    ("signals", WorkspaceStateClass.CANONICAL),
    # Written by the screen daemon (#1141). CACHE, not DERIVED: restore
    # refuses stored derived files, and the daemon rewrites it on its next
    # heartbeat. Never archived; read-only to agents.
    ("daemon-status.json", WorkspaceStateClass.CACHE),
    # Runtime-written Settings truth; agents must not forge or hide a block.
    # CACHE, not DERIVED: restore refuses stored derived files, and the next
    # run of each job records its status again after a restore.
    ("background-inference-status.json", WorkspaceStateClass.CACHE),
    ("background-inference-status.tmp", WorkspaceStateClass.CACHE),
    # Temp names of the settings writers before #1141 (now ``.<name>.<pid>.tmp``):
    # a crash-left one from an older build must not block inventory or backup.
    ("background-inference-settings.tmp", WorkspaceStateClass.CACHE),
    ("model-fabric-settings.tmp", WorkspaceStateClass.CACHE),
    # NEAR TEE catalog-check receipts (ADR-035). Re-acquirable by running the
    # catalog check again, so cache state: never archived, read-only to agents
    # (a forged receipt would open a route), absent until the first check.
    # A restored workspace holds no receipt and the slot fails closed until
    # the operator re-checks the catalog.
    ("near-tee-catalog-receipts.json", WorkspaceStateClass.CACHE),
    # Which NEAR TEE embedding namespaces are completely indexed, with its lock
    # and active marker. Cache state like the index it describes: a restored
    # workspace has neither, so recall is lexical until the next re-index.
    ("near-tee-embedding-index.json", WorkspaceStateClass.CACHE),
    (".near-tee-embedding-index.json.lock", WorkspaceStateClass.CACHE),
    (".near-tee-embedding-index.json.active", WorkspaceStateClass.CACHE),
    # Background NEAR TEE catalog reads (#1178): informational, never
    # consulted by dispatch, rewritten by the next read.
    ("near-tee-catalog-observations.json", WorkspaceStateClass.CACHE),
    # Which NEAR TEE credential fingerprint current capability proofs belong
    # to (#1178). Canonical beside seraph.db proofs and the model-fabric
    # settings so a restore keeps the pairing; written only by settings saves.
    ("near-tee-credential-binding.json", WorkspaceStateClass.CANONICAL),
    # The operator's own server (ADR-040): the last "Check server" result
    # (pinned addresses, model list, endpoint revision). Re-acquirable by
    # checking again, so cache state: never archived, read-only to agents (a
    # forged record would pin another address). A restored workspace holds no
    # record and the slot fails closed (own_server_not_checked) until the
    # operator checks again; the policy keeps the revision floor.
    ("own-server-endpoint.json", WorkspaceStateClass.CACHE),
    # A check of an address not yet saved (ADR-040): kept apart so it never
    # replaces the saved slot's record; promoted on save. Same class.
    ("own-server-endpoint-candidate.json", WorkspaceStateClass.CACHE),
    # The own server's latest Test results (ADR-040 PR 4): the embedding
    # slot's measured dimension and the vision structured-output check, each
    # bound to the exact profile. Re-acquirable by testing again, so cache
    # state; a restored workspace holds none and the embedding slot stays
    # blocked (own_server_embedding_test_required) until the next Test.
    ("own-server-tests.json", WorkspaceStateClass.CACHE),
    ("local-runtime-profile-receipts", WorkspaceStateClass.DERIVED),
    ("lance", WorkspaceStateClass.DERIVED),
    # Local model bundles and pack logs (models/local_onnx from
    # memory/local_onnx_embedder.py; models/local_packs and
    # models/local_pack_logs from model_fabric/local_model_pack.py):
    # re-acquirable from reviewed pinned manifests, never archived, and
    # read-only to agents so bundles cannot be tampered with.
    ("models", WorkspaceStateClass.CACHE),
    # Audio documentation source objects (ADR-033). Re-acquirable evidence, so
    # cache state: never archived and absent until first staged. The canonical
    # attestation rows stay in seraph.db and fail closed with
    # audio_documentation_source_missing until the documentation is staged
    # again. Derived files cannot be used here: restore refuses stored derived
    # files.
    (".model-fabric", WorkspaceStateClass.CACHE),
    (".seraph-extension-snapshots", WorkspaceStateClass.DERIVED),
    (".seraph-workspace-maintenance.lock", WorkspaceStateClass.DERIVED),
    (".seraph-extension-lifecycle.lock", WorkspaceStateClass.DISPOSABLE),
    # Lock files that the first extension change, browser task and repository
    # repair leave behind (#1138). What they record is bound to this directory's
    # inode, so they are never archived; agents must not change them.
    ("extensions-state.json.lock", WorkspaceStateClass.CACHE),
    (".browser-task-lane.lock", WorkspaceStateClass.CACHE),
    (".repo-repair-execution.lock", WorkspaceStateClass.CACHE),
    ("seraph.db-wal", WorkspaceStateClass.DERIVED),
    ("seraph.db-shm", WorkspaceStateClass.DERIVED),
    ("seraph.db-journal", WorkspaceStateClass.DERIVED),
    ("cache", WorkspaceStateClass.CACHE),
    ("tmp", WorkspaceStateClass.DISPOSABLE),
    (".vault-key", WorkspaceStateClass.SECRET_RECOVERY),
    ("google_calendar_token.json", WorkspaceStateClass.SECRET),
)
_OPTIONAL_RUNTIME_SECRET_PATHS = frozenset({"google_calendar_token.json"})
# Written only when the operator first changes a background inference toggle;
# absent means every job keeps its default and older archives restore cleanly.
# Evolution proposals and evaluator receipts are operator state written by the
# harness runtime only after first use (its .lock sits beside the state file).
# The extension lifecycle lock is an fcntl lock file: never archived.
# The NEAR TEE credential binding appears on the first NEAR TEE key save.
_OPTIONAL_RUNTIME_CANONICAL_PATHS = frozenset({"background-inference-settings.json", "evolution",
                                               "near-tee-credential-binding.json", "agent-network-settings.json",
                                               "composition.patch.json", "skills-config.json",
                                               "workflows-config.json", "project-watch",
                                               "seraph.plugins.yaml"})
# Also written only on first use: a new install starts, runs and stops without
# them, so requiring them would refuse its first backup (#1138). What every start
# creates (seraph.db, soul.md, artifacts, extensions, ...) stays required, so an
# empty or wrong directory is still never archived as a workspace.
_FIRST_USE_RUNTIME_CANONICAL_PATHS = frozenset({
    "plans", "reports", "notes", "extensions-state.json", "starter-packs.json",
    "model-fabric-settings.json", "screen-analysis-settings.json",
})
_OPTIONAL_RUNTIME_TRANSIENT_PATHS = frozenset({
    ".seraph-extension-lifecycle.lock",
    "extensions-state.json.lock",
    ".browser-task-lane.lock",
    ".repo-repair-execution.lock",
    # Written on the first scheduler tick; the .tmp exists only mid-write.
    "background-inference-status.json",
    "background-inference-status.tmp",
    "background-inference-settings.tmp",
    "model-fabric-settings.tmp",
    # Written by the screen daemon only while it runs with WORKSPACE_DIR set.
    "daemon-status.json",
    # Written by the first NEAR TEE catalog check / background catalog read.
    "near-tee-catalog-receipts.json",
    "near-tee-catalog-observations.json",
    # Written by the first own-server check (ADR-040).
    "own-server-endpoint.json",
    "own-server-endpoint-candidate.json",
    # Written by the first own-server Test of embeddings or structured output.
    "own-server-tests.json",
    # Written by the first NEAR TEE embedding re-index.
    "near-tee-embedding-index.json",
    ".near-tee-embedding-index.json.lock",
    ".near-tee-embedding-index.json.active",
    # Written only when a local ONNX embedding bundle or local model pack is installed.
    "models",
})
# Runtime writers that stage through ``.<name>.<pid>.tmp`` (#1186): the NEAR
# TEE catalog stores (near_tee_catalog.write_catalog_receipts /
# write_catalog_observations) and the credential binding
# (configuration._write_near_tee_credential_binding). A crash mid-write
# leaves that file behind; declared, it cannot block a backup.
_RUNTIME_ATOMIC_STAGING_TARGETS = (
    "near-tee-catalog-receipts.json",
    "near-tee-catalog-observations.json",
    "near-tee-embedding-index.json",
    "near-tee-credential-binding.json",
    # configuration.write_own_server_endpoint (ADR-040).
    "own-server-endpoint.json",
    "own-server-endpoint-candidate.json",
    # configuration.record_own_server_test (ADR-040 PR 4).
    "own-server-tests.json",
    # agent_network_allowlist.write (#1130 slice 3).
    "agent-network-settings.json",
    # #1141: background inference toggles, the legacy model-fabric settings
    # write and the screen-analysis settings write stage the same way.
    "background-inference-settings.json",
    "model-fabric-settings.json",
    "screen-analysis-settings.json",
    # extensions.state.open_state_staging_file and the owner lock handed to
    # the next generation (lifecycle._ensure_owner_lock_handoff), #1138.
    "extensions-state.json",
    ".seraph-workspace-maintenance.lock",
)
# Canonical runtime state agent file tools may neither read nor write: MCP
# server and stdio proxy settings (inline credentials are possible, and an
# edit reconfigures tool egress outside the Settings consent flow) and private
# mail artifacts, which are readable only through mail read consent.
# composition.patch.json is the operator patch layer (ADR-036 §6, #1204): never agent-writable.
_AGENT_DENIED_RUNTIME_PATHS = frozenset({"mcp-servers.json", "seraph.plugins.yaml", "stdio-proxies.json", "composition.patch.json",
                                         MAIL_PRIVATE_ARTIFACT_ROOT})
# Canonical runtime state owned by a settings or install API.  Agents may
# inspect it, but a direct file edit would bypass that owner's validation and
# consent path (extension enablement, starter packs, model routes, screen
# analysis consent).
_AGENT_READ_ONLY_RUNTIME_PATHS = frozenset(
    {
        "extensions",
        "extensions-state.json",
        "starter-packs.json",
        "skills-config.json",
        "workflows-config.json",
        "project-watch",
        "model-fabric-settings.json",
        "near-tee-credential-binding.json",
        "screen-analysis-settings.json",
        "background-inference-settings.json",
        "agent-network-settings.json",
        # Operator proposal state; only the evolution runtime writes it.
        "evolution",
        # A runtime writer nested inside the canonical ``artifacts`` root,
        # which the registry cannot declare separately (overlapping roots
        # are rejected); agent policy covers it by location.
        "artifacts/tool-package-runtime",
    }
)
# Top-level ``.seraph-*`` names are reserved for runtime locks, snapshots and
# maintenance state, declared or not.
_AGENT_RUNTIME_NAME_PREFIX = ".seraph-"


def canonical_workspace_root(root: str | os.PathLike[str]) -> Path:
    """Resolve the one workspace root used by runtime persistence paths."""
    candidate = Path(root).expanduser()
    if not candidate.is_absolute():
        raise WorkspaceStateError("canonical workspace root must be absolute")
    try:
        metadata = candidate.lstat()
    except FileNotFoundError:
        return candidate.resolve(strict=False)
    except OSError as exc:
        raise WorkspaceStateError("canonical workspace root is not readable") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise UnsupportedWorkspaceEntryError("canonical workspace root must not be a symlink")
    if not stat.S_ISDIR(metadata.st_mode):
        raise WorkspaceStateError("canonical workspace root must be a directory")
    return candidate.resolve(strict=True)


def canonical_workspace_root_identity(root: str | os.PathLike[str]) -> dict[str, int | str]:
    """Return the non-secret identity of the current canonical root directory.

    A lexical path digest alone cannot detect a directory that was removed and
    recreated at the same path. Lifecycle code uses this binding immediately
    before and after every root rename so a stale or replaced root fails closed.
    The raw path is intentionally omitted from the returned receipt.
    """
    resolved = canonical_workspace_root(root)
    try:
        metadata = resolved.lstat()
    except OSError as exc:
        raise WorkspaceStateError("canonical workspace root is not readable") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise UnsupportedWorkspaceEntryError("canonical workspace root must not be a symlink")
    if not stat.S_ISDIR(metadata.st_mode):
        raise WorkspaceStateError("canonical workspace root must be a directory")
    return {
        "path_digest": hashlib.sha256(str(resolved).encode("utf-8")).hexdigest(),
        "device": int(metadata.st_dev),
        "inode": int(metadata.st_ino),
    }


def canonical_workspace_config(root: str | os.PathLike[str]) -> WorkspaceConfig:
    """Build the shared runtime classification config for one root."""
    resolved_root = canonical_workspace_root(root)
    return WorkspaceConfig(
        identity=WorkspaceIdentity(
            workspace_id="workspace-runtime",
            root=resolved_root,
            root_kind=WorkspaceRootKind.PRODUCTION,
        ),
        declared_paths=tuple(
            WorkspacePathSpec(
                path,
                state_class,
                required=path not in (_OPTIONAL_RUNTIME_SECRET_PATHS | _OPTIONAL_RUNTIME_CANONICAL_PATHS
                    | _FIRST_USE_RUNTIME_CANONICAL_PATHS
                    | _OPTIONAL_RUNTIME_TRANSIENT_PATHS),
            )
            for path, state_class in _RUNTIME_PATH_SPECS
        ),
        atomic_staging_targets=_RUNTIME_ATOMIC_STAGING_TARGETS,
        database_path="seraph.db",
    )


def canonical_workspace_registry(root: str | os.PathLike[str]) -> WorkspaceStateRegistry:
    """Return the registry shared by canonical persistence callers."""
    return WorkspaceStateRegistry(canonical_workspace_config(root))


def production_workspace_inventory(root: str | os.PathLike[str]) -> dict[str, Any]:
    """Build an operator receipt for the explicitly configured production root."""
    try:
        registry = canonical_workspace_registry(root)
    except WorkspaceStateError as exc:
        reason = _inventory_failure_reason(exc)
        return {
            "schema_version": "seraph.workspace.inventory.v1",
            "workspace_id": "workspace-runtime",
            "root_kind": WorkspaceRootKind.PRODUCTION.value,
            "status": "blocked",
            "operator_status": "workspace_inventory_blocked",
            "manifest": None,
            "manifest_sha256": None,
            "missing_declared_paths": [],
            "inventory_limits": {
                "max_entries": DEFAULT_MAX_INVENTORY_ENTRIES,
                "max_depth": DEFAULT_MAX_INVENTORY_DEPTH,
                "max_total_bytes": DEFAULT_MAX_INVENTORY_TOTAL_BYTES,
                "max_file_bytes": DEFAULT_MAX_INVENTORY_FILE_BYTES,
            },
            "limit_breach": None,
            "degraded_reasons": [],
            "blocked_reasons": [reason],
            "reason_code": reason,
            "secret_values_included": False,
            "receipt_id": _inventory_receipt_id(
                "workspace-runtime",
                WorkspaceRootKind.PRODUCTION.value,
                "blocked",
                [reason],
            ),
        }
    return registry.build_inventory_receipt()


def canonical_workspace_inventory(root: str | os.PathLike[str]) -> dict[str, Any]:
    """Compatibility name for the production inventory receipt boundary."""
    return production_workspace_inventory(root)


@lru_cache(maxsize=8)
def _agent_access_registry(root: str) -> WorkspaceStateRegistry:
    # Directory searches classify every candidate file; the canonical config
    # depends only on the resolved root, so build it once per root.
    return canonical_workspace_registry(root)


@lru_cache(maxsize=8)
def _agent_protected_paths(root: str) -> tuple[tuple[str, AgentWorkspaceAccess], ...]:
    return _agent_access_registry(root).agent_protected_paths()


class AgentAccessIndex:
    """Agent access for one canonical root, built once per check or scan.

    Building the index lstat()s each protected registry path once.  A
    directory scan then classifies every entry by name (no syscalls) and by
    the entry's own inode, instead of rebuilding that table per file.
    """

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root: Path | None
        try:
            self.root = canonical_workspace_root(root)
            self._registry = _agent_access_registry(str(self.root))
        except WorkspaceStateError:
            self.root = None
            return
        self._identities: dict[tuple[int, int], AgentWorkspaceAccess] = {}
        for logical_path, access in _agent_protected_paths(str(self.root)):
            try:
                metadata = (self.root / logical_path).lstat()
            except OSError:
                continue
            key = (metadata.st_dev, metadata.st_ino)
            self._identities[key] = _strictest_agent_access((self._identities.get(key, access), access))

    def access(
        self,
        resolved_path: str | os.PathLike[str],
        *,
        include_ancestors: bool = True,
    ) -> AgentWorkspaceAccess:
        """Classify an already-resolved path.

        Callers resolve traversal and symlinks first, so the registry judges
        the file the tool will actually open rather than the spelling it was
        given.  Anything outside the canonical root, or under a root the
        registry cannot bind, is denied.  A top-down scan that has already
        classified each parent directory may skip ``include_ancestors``.
        """
        if self.root is None:
            return AgentWorkspaceAccess.DENIED
        try:
            relative = Path(resolved_path).relative_to(self.root)
        except ValueError:
            return AgentWorkspaceAccess.DENIED
        if not relative.parts:
            # The root directory itself is not a file; recursive searches
            # check its children individually.
            return AgentWorkspaceAccess.READ_WRITE
        access = self._registry.agent_workspace_access(relative.as_posix())
        if access is AgentWorkspaceAccess.DENIED or not self._identities:
            return access
        # Name folding cannot model every filesystem's equivalence rules, and
        # hard links give one file several names.  Matching (st_dev, st_ino)
        # against the protected paths catches any alias that opens them.
        depths = range(len(relative.parts), 0, -1) if include_ancestors else (len(relative.parts),)
        matched = [access]
        for depth in depths:
            try:
                metadata = self.root.joinpath(*relative.parts[:depth]).lstat()
            except OSError:
                continue
            identity_access = self._identities.get((metadata.st_dev, metadata.st_ino))
            if identity_access is not None:
                matched.append(identity_access)
        return _strictest_agent_access(matched)


def agent_workspace_view_policy(
    root: str | os.PathLike[str],
) -> tuple[Path, tuple[tuple[str, AgentWorkspaceAccess], ...], Any]:
    """(canonical root, protected paths, per-path classifier) for the process view.

    The OS process sandbox (#1103) classifies each entry at a synthetic level
    with exactly the registry rules agent file tools use.  Raises
    ``WorkspaceStateError`` when the registry cannot bind the root.
    """
    resolved = canonical_workspace_root(root)
    registry = _agent_access_registry(str(resolved))
    return resolved, _agent_protected_paths(str(resolved)), registry.agent_workspace_access


def canonical_agent_workspace_access(
    root: str | os.PathLike[str],
    resolved_path: str | os.PathLike[str],
) -> AgentWorkspaceAccess:
    """Classify one already-resolved path for agent file and process tools."""
    return AgentAccessIndex(root).access(resolved_path)


def canonical_workspace_database_path(root: str | os.PathLike[str]) -> Path:
    """Resolve ``seraph.db`` only after the registry proves canonical ownership."""
    resolved_root = canonical_workspace_root(root)
    registry = canonical_workspace_registry(resolved_root)
    if registry.classify_path("seraph.db") is not WorkspaceStateClass.CANONICAL:
        raise AmbiguousWorkspaceRootsError("seraph.db is not canonically owned")
    return resolved_root / "seraph.db"

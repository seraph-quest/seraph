"""Canonical memory export, derived-index rebuild, and fail-closed archive restore."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any, cast
from urllib.parse import quote

from config.settings import settings
from sqlalchemy import exists, func, or_, update
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import col, select

from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.auth.cancellation import assert_runtime_not_revoked
from src.db.engine import get_session
from src.db.models import (
    AuditEvent,
    Memory,
    MemoryCategory,
    MemoryKind,
    MemoryProposal,
    MemoryProposalDecisionEffect,
    MemoryProposalPrivacyState,
    MemoryProposalProviderContactState,
    MemoryProposalStatus,
    MemorySnapshot,
    MemorySource,
    MemoryStatus,
    MemoryTombstone,
    WorkBoardDecisionAdmissionStatus,
    WorkBoardDecisionReceipt,
    WorkBoardDecisionReceiptStage,
    WorkBoardDecisionStatus,
)
from src.extensions.capability_execution import CapabilityJournalError
from src.security.trust_contract import AuthorityGrant, PrincipalType
from src.workspace import (
    WorkspaceStateClass,
    WorkspaceStateError,
    canonical_workspace_registry,
    canonical_workspace_root,
)
from src.memory.repository_core import (
    DERIVED_VECTOR_PURGE_COVERED,
    DERIVED_VECTOR_PURGE_KEY,
    DERIVED_VECTOR_PURGE_NOT_COVERED,
    DERIVED_VECTOR_PURGE_PENDING,
    _CANONICAL_MEMORY_DELETE_CONTENT,
    _CANONICAL_MEMORY_DELETE_EXPORT_REASON,
    _CANONICAL_MEMORY_REDACTED_STATE,
    _EMPTY_TOMBSTONE_REVISION,
    _MAX_RECOVERY_RECORDS,
    _MAX_RECOVERY_SOURCE_RECORDS,
    _MAX_RECOVERY_SOURCES_PER_RECORD,
    _MEMORY_EXPORT_ENVELOPE_FIELDS,
    _MEMORY_EXPORT_SCHEMA_VERSION,
    _MEMORY_INDEX_SCHEMA_VERSION,
    _MemoryRepositoryBase,
    _begin_canonical_write,
    _build_memory_source,
    _canonical_memory_is_active,
    _coerce_enum,
    _memory_tombstone_revision,
    _normalize_utc_timestamp,
    _now,
    _parse_recovery_timestamp,
    _recovery_json_hash,
    _recovery_timestamp,
    _resolve_canonical_memory_deletion_marker,
    mark_derived_vector_purge_pending,
)
from src.memory.repository_m5 import (
    _m5_normalize_proposal_record,
    _m5_normalize_receipt_record,
    _m5_proposal_archive_payload,
    _m5_receipt_archive_payload,
    _m5_receipt_binding_matches,
    _m5_receipt_integrity_mac,
    _m5_receipt_integrity_matches,
    _m5_receipt_source_matches_proposal,
    _m5_rollback_binding_key_id,
    _m5_rollback_binding_mac,
    _m5_rollback_lifecycle_state,
    _m5_rollback_marker_from_memory,
    _m5_rollback_marker_state,
    _m5_rollback_proposal_id_from_memory,
    _m5_selection_binding_failure_reason,
    _m5_selection_binding_key_id,
    _m5_selection_binding_mac,
    _m5_selection_binding_matches,
    _m5_selection_scope,
    _m5_verified_source_binding,
)

def _memory_export_integrity_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the immutable export envelope covered by ``export_hash``.

    ``artifact_path`` is derived from the export hash and ``artifact_sha256``
    is the checksum of the complete persisted payload, so neither can be part
    of the export-hash input without creating a circular value.
    """

    return {
        key: payload[key]
        for key in _MEMORY_EXPORT_ENVELOPE_FIELDS
        if key in payload
    }


def _memory_export_artifact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the persisted export payload covered by ``artifact_sha256``."""

    return {
        key: value
        for key, value in payload.items()
        if key != "artifact_sha256"
    }


def _bounded_recovery_float(
    value: Any,
    *,
    default: float,
    field_name: str,
    memory_id: str,
    minimum: float = 0.0,
    maximum: float | None = 1.0,
) -> float:
    """Validate numeric archive fields before any restore write occurs."""

    try:
        parsed = float(default if value is None else value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"memory restore record {memory_id} has invalid {field_name}"
        ) from exc
    if not math.isfinite(parsed):
        raise ValueError(f"memory restore record {memory_id} has invalid {field_name}")
    parsed = max(minimum, parsed)
    if maximum is not None:
        parsed = min(maximum, parsed)
    return parsed


def _recovery_authority(
    *,
    actor: str,
    owner_session_id: str | None,
    authenticated_session_id: str | None,
    source_role: str,
) -> tuple[str, str]:
    """Resolve and validate the current runtime operator authority.

    Recovery is a privileged store operation, so request arguments are only
    an envelope to compare with the identity already bound to the current
    execution.  A caller that supplies an actor/session without a runtime
    principal is rejected before any database or artifact work occurs.
    """

    normalized_actor = str(actor or "").strip()
    normalized_owner = str(owner_session_id or "").strip()
    normalized_authenticated = str(authenticated_session_id or "").strip()
    normalized_role = str(source_role or "").strip().lower()

    # The API middleware verifies the operator session before binding this
    # principal.  Check the runtime cancellation guard as well so an in-flight
    # request cannot continue recovery after that session is revoked.
    try:
        assert_runtime_not_revoked()
    except PermissionError as exc:
        raise PermissionError(str(exc)) from exc
    principal = get_current_trust_principal()
    runtime_session = str(get_current_session_id() or "").strip()
    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    principal_type = getattr(getattr(principal, "principal_type", None), "value", None) or str(
        getattr(principal, "principal_type", "") or ""
    ).strip().lower()
    principal_session = str(getattr(principal, "session_id", "") or "").strip()
    operator_session = str(getattr(principal, "operator_session_id", "") or "").strip()
    grants = {
        str(getattr(grant, "value", grant)).strip()
        for grant in getattr(principal, "grants", ())
    }
    if (
        principal is None
        or principal_type != PrincipalType.OPERATOR.value
        or not bool(getattr(principal, "authenticated", False))
        or bool(getattr(principal, "revoked", False))
        or not principal_id
        or not runtime_session
        or principal_session != runtime_session
        or operator_session != runtime_session
        or AuthorityGrant.CAPABILITY_EXECUTE.value not in grants
    ):
        raise PermissionError("memory recovery requires a current authenticated operator runtime")
    if not normalized_actor or normalized_actor != principal_id:
        raise PermissionError("memory recovery actor does not match the authenticated principal")
    if not normalized_owner or not normalized_authenticated:
        raise PermissionError("memory recovery requires an authenticated owner session")
    if normalized_owner != runtime_session or normalized_authenticated != runtime_session:
        raise PermissionError("memory owner session does not match the authenticated session")
    if normalized_role != "operator":
        raise PermissionError("memory recovery source role must be operator")
    return principal_id, runtime_session


def _recovery_artifact_path(*, kind: str, digest: str) -> tuple[Path, str]:
    """Resolve a derived/canonical artifact through the workspace registry."""

    try:
        root = canonical_workspace_root(settings.workspace_dir)
        registry = canonical_workspace_registry(root)
        logical_root = "artifacts" if kind == "export" else "cache"
        expected_class = (
            WorkspaceStateClass.CANONICAL
            if logical_root == "artifacts"
            else WorkspaceStateClass.CACHE
        )
        if registry.classify_path(logical_root) is not expected_class:
            raise RuntimeError(f"memory recovery {kind} path is not workspace-owned")
        logical_directory = root / logical_root
        try:
            logical_stat = logical_directory.lstat()
        except FileNotFoundError:
            logical_stat = None
        if logical_stat is not None and (
            stat.S_ISLNK(logical_stat.st_mode) or not stat.S_ISDIR(logical_stat.st_mode)
        ):
            raise RuntimeError(f"memory recovery {kind} workspace root is not a regular directory")
        logical_directory.mkdir(parents=False, exist_ok=True)
        if stat.S_ISLNK(logical_directory.lstat().st_mode) or not stat.S_ISDIR(logical_directory.stat().st_mode):
            raise RuntimeError(f"memory recovery {kind} workspace root is not a regular directory")
        directory = root / logical_root / "memory-recovery"
        # Check a replaced nested path before mkdir follows a possible link.
        try:
            directory_stat = directory.lstat()
        except FileNotFoundError:
            directory_stat = None
        if directory_stat is not None and (
            stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode)
        ):
            raise RuntimeError(f"memory recovery {kind} path is not a regular directory")
        directory.mkdir(parents=True, exist_ok=True)
        # The registry owns the top-level path.  Refuse a replaced nested
        # directory before writing a recovery artifact into it.
        if stat.S_ISLNK(directory.lstat().st_mode) or not stat.S_ISDIR(directory.stat().st_mode):
            raise RuntimeError(f"memory recovery {kind} path is not a regular directory")
        filename = f"{kind}-{digest[:24]}.json"
        return directory / filename, f"{logical_root}/memory-recovery/{filename}"
    except (WorkspaceStateError, OSError) as exc:
        raise RuntimeError(f"memory recovery {kind} workspace path is unavailable") from exc


def _write_recovery_artifact(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write one bounded JSON recovery artifact with private mode."""

    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    parent = path.parent
    if path.exists() or path.is_symlink():
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
            raise RuntimeError("memory recovery artifact path is not a regular file")
    try:
        file_descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=str(parent),
        )
    except OSError as exc:
        raise RuntimeError("memory recovery artifact workspace is not writable") from exc
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(file_descriptor, 0o600)
        with os.fdopen(file_descriptor, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    except OSError as exc:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise RuntimeError("memory recovery artifact could not be committed") from exc
    except Exception:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _archive_memory_payload(memory: Memory, sources: list[MemorySource]) -> dict[str, Any]:
    try:
        parsed_metadata = json.loads(memory.metadata_json or "{}")
    except (TypeError, json.JSONDecodeError):
        parsed_metadata = {}
    metadata = parsed_metadata if isinstance(parsed_metadata, dict) else {}
    return {
        "id": memory.id,
        "content": memory.content,
        "category": _coerce_enum(memory.category, MemoryCategory).value,
        "kind": _coerce_enum(memory.kind, MemoryKind).value,
        "summary": memory.summary,
        "confidence": float(memory.confidence or 0.0),
        "importance": float(memory.importance or 0.0),
        "reinforcement": float(memory.reinforcement or 0.0),
        "status": _coerce_enum(memory.status, MemoryStatus).value,
        "subject_entity_id": memory.subject_entity_id,
        "project_entity_id": memory.project_entity_id,
        "source_session_id": memory.source_session_id,
        "embedding_id": memory.embedding_id,
        "scope_key": memory.scope_key,
        "metadata": metadata,
        "created_at": _recovery_timestamp(memory.created_at),
        "updated_at": _recovery_timestamp(memory.updated_at),
        "last_confirmed_at": _recovery_timestamp(memory.last_confirmed_at),
        "sources": [
            {
                "id": source.id,
                "source_type": source.source_type,
                "source_session_id": source.source_session_id,
                "source_message_id": source.source_message_id,
                "snippet": source.snippet,
                "created_at": _recovery_timestamp(source.created_at),
            }
            for source in sources
        ],
    }



class MemoryRepositoryRecoveryMixin(_MemoryRepositoryBase):
    """Export, index rebuild, and restore operations for canonical memory state."""

    async def export_canonical_memory_state(
        self,
        *,
        actor: str,
        owner_session_id: str,
        authenticated_session_id: str,
        source_role: str = "operator",
        limit: int = _MAX_RECOVERY_RECORDS,
    ) -> dict[str, Any]:
        """Export canonical memory rows and the content-free delete ledger.

        The export is assembled while a SQLite ``BEGIN IMMEDIATE`` transaction
        is held.  This gives the operator one tombstone revision and one row
        set, so a concurrent merge cannot produce a self-inconsistent archive.
        Deleted rows are intentionally absent; their IDs remain represented by
        content-free tombstones so an older archive cannot revive them.
        """

        normalized_actor, normalized_owner = _recovery_authority(
            actor=actor,
            owner_session_id=owner_session_id,
            authenticated_session_id=authenticated_session_id,
            source_role=source_role,
        )
        bounded_limit = min(max(int(limit), 1), _MAX_RECOVERY_RECORDS)
        reconciliation: dict[str, Any] = dict(
            await self.reconcile_memory_tombstones(owner_session_id=normalized_owner)
        )
        if reconciliation.get("status") != "ready":
            return {
                "schema_version": _MEMORY_EXPORT_SCHEMA_VERSION,
                "owner_session_id": normalized_owner,
                "status": "degraded_no_learning",
                "degraded": True,
                "operator_status": "canonical_memory_recovery_degraded",
                "no_learning_reason": "canonical tombstone ledger requires repair",
                "provenance": {
                    "kind": "operator_memory_export",
                    "actor": normalized_actor,
                    "source_role": source_role,
                    "owner_session_id": normalized_owner,
                },
                "reconciliation": reconciliation,
                "memories": [],
                "tombstones": [],
                "m5_proposals": [],
                "m5_decision_receipts": [],
                "memory_ids": [],
                "tombstone_ids": [],
                "artifact_path": None,
                "artifact_sha256": None,
            }

        async with self._canonical_memory_lock:
            async with get_session() as db:
                await _begin_canonical_write(db)
                current_revision = await _memory_tombstone_revision(
                    db,
                    owner_session_id=normalized_owner,
                )
                tombstones = (
                    await db.execute(
                        select(MemoryTombstone)
                        .join(Memory, col(Memory.id) == col(MemoryTombstone.memory_id))
                        .where(Memory.source_session_id == normalized_owner)
                        .order_by(
                            col(MemoryTombstone.created_at).asc(),
                            col(MemoryTombstone.id).asc(),
                        )
                    )
                ).scalars().all()
                tombstone_ids = {tombstone.memory_id for tombstone in tombstones}
                statement = (
                    select(Memory)
                    .where(~exists().where(col(MemoryTombstone.memory_id) == col(Memory.id)))
                    .where(Memory.source_session_id == normalized_owner)
                    .order_by(col(Memory.updated_at).asc(), col(Memory.id).asc())
                    .limit(bounded_limit)
                )
                memories = (await db.execute(statement)).scalars().all()
                memories = [
                    memory
                    for memory in memories
                    if memory.id not in tombstone_ids
                    and _resolve_canonical_memory_deletion_marker(memory) is None
                ]
                memory_ids = [memory.id for memory in memories]
                source_rows: dict[str, list[MemorySource]] = {memory_id: [] for memory_id in memory_ids}
                if memory_ids:
                    source_result = await db.execute(
                        select(MemorySource)
                        .where(col(MemorySource.memory_id).in_(memory_ids))
                        .order_by(col(MemorySource.created_at).asc(), col(MemorySource.id).asc())
                        .limit(_MAX_RECOVERY_SOURCE_RECORDS + 1)
                    )
                    sources = source_result.scalars().all()
                    if len(sources) > _MAX_RECOVERY_SOURCE_RECORDS:
                        raise ValueError(
                            "memory recovery source provenance exceeds the recovery limit"
                        )
                    for source in sources:
                        source_owner = str(source.source_session_id or "").strip()
                        if source_owner != normalized_owner:
                            raise PermissionError(
                                "memory recovery source provenance does not match the authenticated owner"
                            )
                        source_rows.setdefault(source.memory_id, []).append(source)
                memory_payloads = [
                    _archive_memory_payload(memory, source_rows.get(memory.id, []))
                    for memory in memories
                ]
                tombstone_payloads = [
                    {
                        "id": tombstone.id,
                        "memory_id": tombstone.memory_id,
                        "actor": tombstone.actor,
                        "reason": tombstone.reason,
                        "created_at": _recovery_timestamp(tombstone.created_at),
                    }
                    for tombstone in tombstones
                ]
                # M5 exports are content free and owner scoped.  Candidate
                # text/scope is omitted so an archive cannot become a second
                # retrieval store; canonical memory rows and tombstones remain
                # the authority on restore.
                proposals = (
                    await db.execute(
                        select(MemoryProposal)
                        .where(
                            MemoryProposal.owner_principal_id == normalized_actor,
                            MemoryProposal.owner_session_id == normalized_owner,
                        )
                        .order_by(col(MemoryProposal.created_at).asc(), col(MemoryProposal.proposal_id).asc())
                        .limit(bounded_limit)
                    )
                ).scalars().all()
                m5_proposal_payloads = [
                    _m5_proposal_archive_payload(proposal) for proposal in proposals
                ]
                receipts = (
                    await db.execute(
                        select(WorkBoardDecisionReceipt)
                        .where(
                            WorkBoardDecisionReceipt.owner_principal_id == normalized_actor,
                            WorkBoardDecisionReceipt.owner_session_id == normalized_owner,
                        )
                        .order_by(col(WorkBoardDecisionReceipt.created_at).asc(), col(WorkBoardDecisionReceipt.receipt_id).asc())
                        .limit(bounded_limit)
                    )
                ).scalars().all()
                m5_receipt_payloads = [
                    _m5_receipt_archive_payload(receipt) for receipt in receipts
                ]

        body: dict[str, Any] = {
            "schema_version": _MEMORY_EXPORT_SCHEMA_VERSION,
            "owner_session_id": normalized_owner,
            "canonical_tombstone_revision": current_revision,
            "memories": memory_payloads,
            "tombstones": tombstone_payloads,
            "m5_proposals": m5_proposal_payloads,
            "m5_decision_receipts": m5_receipt_payloads,
        }
        payload = {
            **body,
            "generated_at": _now().isoformat(),
            "status": "ready",
            "degraded": False,
            "operator_status": "canonical_memory_export_ready",
            "provenance": {
                "kind": "operator_memory_export",
                "actor": normalized_actor,
                "source_role": source_role,
                "owner_session_id": normalized_owner,
            },
            "no_learning_reason": None,
            "reconciliation": reconciliation,
            "counts": {
                "memories": len(memory_payloads),
                "tombstones": len(tombstone_payloads),
                "sources": sum(len(item.get("sources", [])) for item in memory_payloads),
                "m5_proposals": len(m5_proposal_payloads),
                "m5_decision_receipts": len(m5_receipt_payloads),
                "limit": bounded_limit,
            },
            "memory_ids": [item["id"] for item in memory_payloads],
            "tombstone_ids": [item["id"] for item in tombstone_payloads],
        }
        export_hash = _recovery_json_hash(_memory_export_integrity_payload(payload))
        payload["export_hash"] = export_hash
        artifact_path, logical_path = _recovery_artifact_path(kind="export", digest=export_hash)
        payload["artifact_path"] = logical_path
        payload["artifact_sha256"] = _recovery_json_hash(_memory_export_artifact_payload(payload))
        _write_recovery_artifact(artifact_path, payload)
        return payload

    async def rebuild_canonical_memory_index(
        self,
        *,
        actor: str,
        owner_session_id: str,
        authenticated_session_id: str,
        source_role: str = "operator",
        limit: int = _MAX_RECOVERY_RECORDS,
    ) -> dict[str, Any]:
        """Rebuild a deterministic local derived index from canonical rows.

        This path deliberately performs no embedding/provider call.  The
        resulting index is a bounded lexical identity/content digest manifest;
        semantic quality remains ``unavailable`` and is surfaced as degraded
        rather than inferred from the presence of an index file.
        """

        normalized_actor, normalized_owner = _recovery_authority(
            actor=actor,
            owner_session_id=owner_session_id,
            authenticated_session_id=authenticated_session_id,
            source_role=source_role,
        )
        bounded_limit = min(max(int(limit), 1), _MAX_RECOVERY_RECORDS)
        reconciliation: dict[str, Any] = dict(
            await self.reconcile_memory_tombstones(owner_session_id=normalized_owner)
        )
        if reconciliation.get("status") != "ready":
            return {
                "schema_version": _MEMORY_INDEX_SCHEMA_VERSION,
                "owner_session_id": normalized_owner,
                "status": "degraded_no_learning",
                "degraded": True,
                "operator_status": "canonical_memory_index_rebuild_degraded",
                "no_learning_reason": "canonical tombstone ledger requires repair",
                "provenance": {
                    "kind": "operator_memory_rebuild",
                    "actor": normalized_actor,
                    "source_role": source_role,
                    "owner_session_id": normalized_owner,
                },
                "reconciliation": reconciliation,
                "records": [],
                "memory_ids": [],
                "artifact_path": None,
                "artifact_sha256": None,
                "semantic_index_status": "unavailable",
            }
        memories = [
            memory
            for memory in await self.list_memories_for_reindex(limit=bounded_limit)
            if memory.source_session_id == normalized_owner
        ]
        tombstone_revision = await self.get_memory_tombstone_revision(owner_session_id=normalized_owner)
        records: list[dict[str, Any]] = []
        for memory in memories:
            try:
                memory_metadata = json.loads(memory.metadata_json or "{}")
            except (TypeError, json.JSONDecodeError):
                memory_metadata = {}
            records.append(
                {
                    "id": memory.id,
                    "kind": _coerce_enum(memory.kind, MemoryKind).value,
                    "category": _coerce_enum(memory.category, MemoryCategory).value,
                    "content_sha256": hashlib.sha256(memory.content.encode("utf-8")).hexdigest(),
                    "source_session_id": memory.source_session_id,
                    "updated_at": _recovery_timestamp(memory.updated_at),
                    "provenance": (
                        memory_metadata.get("provenance")
                        if isinstance(memory_metadata, dict)
                        else {}
                    ),
                }
            )
        body: dict[str, Any] = {
            "schema_version": _MEMORY_INDEX_SCHEMA_VERSION,
            "owner_session_id": normalized_owner,
            "canonical_tombstone_revision": tombstone_revision,
            "retrieval_mode": "deterministic_canonical_lexical",
            "semantic_index_status": "unavailable",
            "records": records,
        }
        index_hash = _recovery_json_hash(body)
        payload = {
            **body,
            "index_hash": index_hash,
            "generated_at": _now().isoformat(),
            "status": "ready",
            "degraded": False,
            "operator_status": "canonical_memory_index_rebuilt",
            "provenance": {
                "kind": "operator_memory_rebuild",
                "actor": normalized_actor,
                "source_role": source_role,
                "owner_session_id": normalized_owner,
            },
            "no_learning_reason": "semantic index unavailable; deterministic lexical index only",
            "memory_ids": [record["id"] for record in records],
            "counts": {"records": len(records), "limit": bounded_limit},
        }
        artifact_path, logical_path = _recovery_artifact_path(kind="index", digest=index_hash)
        payload["artifact_path"] = logical_path
        payload["artifact_sha256"] = _recovery_json_hash(payload)
        _write_recovery_artifact(artifact_path, payload)
        return payload

    async def restore_canonical_memory_state(
        self,
        archive: dict[str, Any],
        *,
        actor: str,
        owner_session_id: str,
        authenticated_session_id: str,
        source_role: str = "operator",
    ) -> dict[str, Any]:
        """Restore missing canonical rows while honoring current tombstones.

        Restore is additive and tombstone-aware.  An older archive can repair a
        missing row, but it cannot overwrite a newer row or reintroduce an ID
        present in the current delete ledger.  Every archive record is checked
        before the first database write so a forged owner/session/source role
        cannot produce a partial restore.
        """

        normalized_actor, normalized_owner = _recovery_authority(
            actor=actor,
            owner_session_id=owner_session_id,
            authenticated_session_id=authenticated_session_id,
            source_role=source_role,
        )
        if not isinstance(archive, dict):
            raise ValueError("memory restore archive must be an object")
        if archive.get("schema_version") != _MEMORY_EXPORT_SCHEMA_VERSION:
            raise ValueError("unknown memory restore archive version")
        archive_owner = str(archive.get("owner_session_id") or "").strip()
        if archive_owner != normalized_owner:
            raise PermissionError("memory archive owner does not match the authenticated session")
        records = archive.get("memories")
        if not isinstance(records, list):
            raise ValueError("memory restore archive memories must be a list")
        if len(records) > _MAX_RECOVERY_RECORDS:
            raise ValueError("memory restore archive is too large")
        archive_tombstones = archive.get("tombstones", [])
        if not isinstance(archive_tombstones, list):
            raise ValueError("memory restore archive tombstones must be a list")
        if len(archive_tombstones) > _MAX_RECOVERY_RECORDS:
            raise ValueError("memory restore archive tombstones are too large")
        supplied_archive_hash = archive.get("export_hash")
        if not isinstance(supplied_archive_hash, str) or not re.fullmatch(
            r"[0-9a-f]{64}", supplied_archive_hash
        ):
            raise ValueError("memory restore archive export hash is required")
        missing_envelope_fields = [
            field
            for field in _MEMORY_EXPORT_ENVELOPE_FIELDS
            if field not in archive and field not in {"m5_proposals", "m5_decision_receipts"}
        ]
        if missing_envelope_fields:
            raise ValueError(
                "memory restore archive is missing envelope fields: "
                + ", ".join(missing_envelope_fields)
            )
        expected_archive_hash = _recovery_json_hash(
            _memory_export_integrity_payload(archive)
        )
        if not hmac.compare_digest(supplied_archive_hash, expected_archive_hash):
            raise ValueError("memory restore archive hash mismatch")
        expected_artifact_path = (
            f"artifacts/memory-recovery/export-{supplied_archive_hash[:24]}.json"
        )
        if archive.get("artifact_path") != expected_artifact_path:
            raise ValueError("memory restore archive artifact path does not match its export hash")
        supplied_artifact_hash = archive.get("artifact_sha256")
        if not isinstance(supplied_artifact_hash, str) or not re.fullmatch(
            r"[0-9a-f]{64}", supplied_artifact_hash
        ):
            raise ValueError("memory restore archive artifact hash is required")
        expected_artifact_hash = _recovery_json_hash(_memory_export_artifact_payload(archive))
        if not hmac.compare_digest(supplied_artifact_hash, expected_artifact_hash):
            raise ValueError("memory restore archive artifact hash mismatch")
        if archive.get("status") != "ready":
            raise ValueError("memory restore archive status is not ready")
        provenance = archive.get("provenance")
        if (
            not isinstance(provenance, dict)
            or provenance.get("actor") != normalized_actor
            or provenance.get("owner_session_id") != normalized_owner
        ):
            raise PermissionError("memory restore archive provenance owner does not match the authenticated session")
        archive_m5_proposals = archive.get("m5_proposals", [])
        if not isinstance(archive_m5_proposals, list):
            raise ValueError("memory restore archive M5 proposals must be a list")
        if len(archive_m5_proposals) > _MAX_RECOVERY_RECORDS:
            raise ValueError("memory restore archive M5 proposals are too large")
        archive_m5_receipts = archive.get("m5_decision_receipts", [])
        if not isinstance(archive_m5_receipts, list):
            raise ValueError("memory restore archive M5 decision receipts must be a list")
        if len(archive_m5_receipts) > _MAX_RECOVERY_RECORDS:
            raise ValueError("memory restore archive M5 decision receipts are too large")
        counts = archive.get("counts")
        if not isinstance(counts, dict):
            raise ValueError("memory restore archive counts must be an object")
        for count_name, actual_count in (
            ("memories", len(records)),
            ("tombstones", len(archive_tombstones)),
            ("m5_proposals", len(archive_m5_proposals)),
            ("m5_decision_receipts", len(archive_m5_receipts)),
        ):
            supplied_count = counts.get(count_name)
            if count_name in {"m5_proposals", "m5_decision_receipts"} and count_name not in counts:
                supplied_count = 0
            if isinstance(supplied_count, bool) or not isinstance(supplied_count, int) or supplied_count != actual_count:
                raise ValueError(f"memory restore archive count mismatch for {count_name}")
        memory_ids = archive.get("memory_ids")
        if not isinstance(memory_ids, list) or memory_ids != [record.get("id") for record in records]:
            raise ValueError("memory restore archive memory ids do not match records")
        tombstone_ids = archive.get("tombstone_ids")
        if not isinstance(tombstone_ids, list) or tombstone_ids != [record.get("id") for record in archive_tombstones]:
            raise ValueError("memory restore archive tombstone ids do not match records")
        normalized_m5_proposals = [
            _m5_normalize_proposal_record(
                record,
                owner_principal_id=normalized_actor,
                owner_session_id=normalized_owner,
            )
            for record in archive_m5_proposals
        ]
        normalized_m5_receipts = [
            _m5_normalize_receipt_record(
                record,
                owner_principal_id=normalized_actor,
                owner_session_id=normalized_owner,
            )
            for record in archive_m5_receipts
        ]
        if len({record["proposal_id"] for record in normalized_m5_proposals}) != len(normalized_m5_proposals):
            raise ValueError("memory restore archive contains duplicate M5 proposal ids")
        receipt_binding_digests = [record["receipt_binding_digest"] for record in normalized_m5_receipts]
        if len({record["receipt_id"] for record in normalized_m5_receipts}) != len(normalized_m5_receipts):
            raise ValueError("memory restore archive contains duplicate M5 receipt ids")
        if len(set(receipt_binding_digests)) != len(receipt_binding_digests):
            raise ValueError("memory restore archive contains duplicate M5 receipt bindings")
        normalized_tombstones: list[dict[str, Any]] = []
        seen_tombstone_ids: set[str] = set()
        seen_tombstone_memory_ids: set[str] = set()
        for tombstone in archive_tombstones:
            if not isinstance(tombstone, dict):
                raise ValueError("memory restore archive contains an invalid tombstone")
            tombstone_id = str(tombstone.get("id") or "").strip()
            tombstone_memory_id = str(tombstone.get("memory_id") or "").strip()
            if (
                not tombstone_id
                or len(tombstone_id) > 255
                or "\x00" in tombstone_id
                or not tombstone_memory_id
                or len(tombstone_memory_id) > 255
                or "\x00" in tombstone_memory_id
            ):
                raise ValueError("memory restore archive contains an invalid tombstone identity")
            if tombstone_id in seen_tombstone_ids or tombstone_memory_id in seen_tombstone_memory_ids:
                raise ValueError("memory restore archive contains duplicate tombstones")
            seen_tombstone_ids.add(tombstone_id)
            seen_tombstone_memory_ids.add(tombstone_memory_id)
            tombstone_actor = str(tombstone.get("actor") or "").strip()
            tombstone_reason = str(tombstone.get("reason") or "").strip()
            if not tombstone_actor or len(tombstone_actor) > 255 or len(tombstone_reason) > 255:
                raise ValueError("memory restore archive contains an invalid tombstone audit field")
            tombstone_created_at = _parse_recovery_timestamp(
                tombstone.get("created_at"),
                field_name="tombstone.created_at",
            )
            if tombstone_created_at is None:
                raise ValueError("memory restore archive tombstone is missing created_at")
            normalized_tombstones.append(
                {
                    "id": tombstone_id,
                    "memory_id": tombstone_memory_id,
                    "actor": tombstone_actor,
                    "reason": tombstone_reason,
                    "created_at": tombstone_created_at,
                }
            )
        normalized_records: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        normalized_source_count = 0
        for record in records:
            if not isinstance(record, dict):
                raise ValueError("memory restore archive contains an invalid record")
            memory_id = str(record.get("id") or "").strip()
            if not memory_id or len(memory_id) > 255 or "\x00" in memory_id:
                raise ValueError("memory restore archive contains an invalid memory id")
            if memory_id in seen_ids:
                raise ValueError("memory restore archive contains duplicate memory ids")
            seen_ids.add(memory_id)
            content = record.get("content")
            if not isinstance(content, str) or not content.strip() or "\x00" in content:
                raise ValueError(f"memory restore record {memory_id} has invalid content")
            if len(content) > 1_000_000:
                raise ValueError(f"memory restore record {memory_id} is too large")
            source_session_id = str(record.get("source_session_id") or "").strip()
            if not source_session_id:
                raise PermissionError(
                    f"memory restore record {memory_id} requires an owner session"
                )
            if source_session_id != normalized_owner:
                raise PermissionError(
                    f"memory restore record {memory_id} belongs to another owner session"
                )
            try:
                normalized_kind = _coerce_enum(record.get("kind"), MemoryKind)
                normalized_category = _coerce_enum(record.get("category"), MemoryCategory)
                normalized_status = _coerce_enum(record.get("status", MemoryStatus.active.value), MemoryStatus)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"memory restore record {memory_id} has an invalid enum") from exc
            created_at = _parse_recovery_timestamp(record.get("created_at"), field_name="created_at")
            updated_at = _parse_recovery_timestamp(record.get("updated_at"), field_name="updated_at")
            if created_at is None or updated_at is None:
                raise ValueError(f"memory restore record {memory_id} is missing timestamps")
            metadata = record.get("metadata", {})
            if not isinstance(metadata, dict):
                raise ValueError(f"memory restore record {memory_id} metadata must be an object")
            raw_marker = str(metadata.get("archived_reason") or "").strip().lower()
            raw_operator_control = metadata.get("operator_control")
            if raw_marker == _CANONICAL_MEMORY_DELETE_EXPORT_REASON or (
                isinstance(raw_operator_control, dict)
                and str(raw_operator_control.get("delete_export_state") or "").strip().lower()
                == _CANONICAL_MEMORY_REDACTED_STATE
            ):
                raise ValueError(f"memory restore record {memory_id} is a deleted canonical record")
            sources = record.get("sources", [])
            if not isinstance(sources, list):
                raise ValueError(f"memory restore record {memory_id} sources must be a list")
            if len(sources) > _MAX_RECOVERY_SOURCES_PER_RECORD:
                raise ValueError(
                    f"memory restore record {memory_id} sources exceed the per-record recovery limit"
                )
            if normalized_source_count + len(sources) > _MAX_RECOVERY_SOURCE_RECORDS:
                raise ValueError("memory restore source provenance exceeds the recovery limit")
            normalized_source_count += len(sources)
            normalized_sources: list[dict[str, Any]] = []
            for source in sources:
                if not isinstance(source, dict):
                    raise ValueError(f"memory restore record {memory_id} has an invalid source")
                source_id = str(source.get("id") or "").strip() or None
                if source_id is not None and (len(source_id) > 255 or "\x00" in source_id):
                    raise ValueError(f"memory restore record {memory_id} has an invalid source id")
                source_session = str(source.get("source_session_id") or "").strip() or normalized_owner
                if source_session != normalized_owner:
                    raise PermissionError(
                        f"memory restore source for {memory_id} belongs to another owner session"
                    )
                source_created_at = _parse_recovery_timestamp(
                    source.get("created_at"), field_name="source.created_at"
                )
                normalized_sources.append(
                    {
                        "id": source_id,
                        "source_type": str(source.get("source_type") or "session").strip() or "session",
                        "source_session_id": source_session,
                        "source_message_id": str(source.get("source_message_id") or "").strip() or None,
                        "snippet": self._normalize_source_snippet(source.get("snippet")),
                        "created_at": source_created_at,
                    }
                )
            clean_metadata = {
                str(key): value
                for key, value in metadata.items()
                if str(key) not in {"operator_control", "provenance", "privacy_boundary"}
            }
            privacy_boundary = str(metadata.get("privacy_boundary") or "operator_visible").strip().lower()
            if privacy_boundary in {"operator_visible", "private", "sensitive", "source_bound"}:
                clean_metadata["privacy_boundary"] = privacy_boundary
            clean_metadata["provenance"] = {
                "kind": "operator_memory_restore",
                "actor": normalized_actor,
                "source": "authenticated_memory_recovery",
                "owner_session_id": normalized_owner,
                "restored_at": _now().isoformat(),
            }
            clean_metadata["operator_control"] = {
                "last_action": "restore_memory",
                "last_actor": normalized_actor,
                "last_reason": "authenticated memory archive restore",
                "last_action_at": _now().isoformat(),
            }
            normalized_records.append(
                {
                    "id": memory_id,
                    "content": content.strip(),
                    "category": normalized_category,
                    "kind": normalized_kind,
                    "summary": record.get("summary") if isinstance(record.get("summary"), str) else None,
                    "confidence": _bounded_recovery_float(
                        record.get("confidence"),
                        default=0.5,
                        field_name="confidence",
                        memory_id=memory_id,
                    ),
                    "importance": _bounded_recovery_float(
                        record.get("importance"),
                        default=0.5,
                        field_name="importance",
                        memory_id=memory_id,
                    ),
                    "reinforcement": _bounded_recovery_float(
                        record.get("reinforcement"),
                        default=1.0,
                        field_name="reinforcement",
                        memory_id=memory_id,
                        maximum=None,
                    ),
                    "status": normalized_status,
                    "subject_entity_id": str(record.get("subject_entity_id") or "").strip() or None,
                    "project_entity_id": str(record.get("project_entity_id") or "").strip() or None,
                    "source_session_id": source_session_id,
                    "embedding_id": str(record.get("embedding_id") or "").strip() or None,
                    "scope_key": str(record.get("scope_key") or "").strip() or None,
                    "metadata_json": json.dumps(clean_metadata, sort_keys=True),
                    "created_at": created_at,
                    "updated_at": updated_at,
                    "last_confirmed_at": _parse_recovery_timestamp(
                        record.get("last_confirmed_at"), field_name="last_confirmed_at"
                    ),
                    "sources": normalized_sources,
                }
            )

        restored_ids: list[str] = []
        suppressed_ids: list[str] = []
        conflict_ids: list[str] = []
        owner_conflict_ids: list[str] = []
        source_count = 0
        applied_tombstone_ids: list[str] = []
        m5_restored_proposal_ids: list[str] = []
        m5_suppressed_proposal_ids: list[str] = []
        m5_blocked_proposal_ids: list[str] = []
        m5_proposal_conflict_ids: list[str] = []
        m5_restored_receipt_ids: list[str] = []
        m5_blocked_receipt_ids: list[str] = []
        m5_receipt_conflict_ids: list[str] = []
        m5_owner_conflict_ids: list[str] = []
        m5_rollback_quarantined_memory_ids: list[str] = []

        def _mark_m5_receipt_blocked(receipt_id: str) -> None:
            if receipt_id not in m5_blocked_receipt_ids:
                m5_blocked_receipt_ids.append(receipt_id)

        unverifiable_receipt_proposal_ids = {
            candidate["source_proposal_id"]
            for candidate in normalized_m5_receipts
            if candidate["source_proposal_id"] and not _m5_receipt_integrity_matches(candidate)
        }

        async def _redact_memory_for_tombstone(db, memory: Memory, tombstone: MemoryTombstone) -> None:
            try:
                metadata = json.loads(memory.metadata_json or "{}")
            except (TypeError, json.JSONDecodeError):
                metadata = {}
            if not isinstance(metadata, dict):
                metadata = {}
            operator_control = metadata.get("operator_control")
            if not isinstance(operator_control, dict):
                operator_control = {}
            operator_control.update(
                {
                    "last_action": "propagate_delete_export",
                    "last_actor": tombstone.actor,
                    "last_reason": tombstone.reason,
                    "last_action_at": _recovery_timestamp(tombstone.created_at),
                    "delete_export_state": _CANONICAL_MEMORY_REDACTED_STATE,
                    "provider_propagation_state": "runtime_receipt_only_no_full_provider_parity_claim",
                }
            )
            metadata["operator_control"] = operator_control
            metadata["archived_reason"] = _CANONICAL_MEMORY_DELETE_EXPORT_REASON
            metadata["canonical_tombstone_id"] = tombstone.id
            metadata["provenance"] = {
                "kind": "operator_propagate_delete_export",
                "actor": tombstone.actor,
                "source": "canonical_tombstone_ledger",
                "recorded_at": _recovery_timestamp(tombstone.created_at),
            }
            mark_derived_vector_purge_pending(metadata)
            memory.status = MemoryStatus.archived
            memory.content = _CANONICAL_MEMORY_DELETE_CONTENT
            memory.summary = _CANONICAL_MEMORY_DELETE_CONTENT
            memory.confidence = 0.0
            memory.importance = 0.0
            memory.reinforcement = 0.0
            memory.metadata_json = json.dumps(metadata, sort_keys=True)
            memory.updated_at = tombstone.created_at
            db.add(memory)
            await db.execute(
                update(MemorySource)
                .where(col(MemorySource.memory_id) == memory.id)
                .where(col(MemorySource.snippet).is_not(None))
                .values(snippet=None)
            )

        async def _m5_memory_binding_is_active(
            db,
            *,
            memory_id: str | None,
            content_digest: str | None,
            proposal_id: str | None,
            source_context_digest: str | None = None,
            decision_effect: Any | None = None,
            memory_scope: Any | None = None,
            source_binding: Any | None = None,
        ) -> bool:
            if not memory_id or not content_digest:
                return False
            memory = (
                await db.execute(select(Memory).where(Memory.id == memory_id))
            ).scalars().first()
            if (
                memory is None
                or str(memory.source_session_id or "").strip() != normalized_owner
                or not _canonical_memory_is_active(memory)
                or _resolve_canonical_memory_deletion_marker(memory) is not None
            ):
                return False
            tombstone = (
                await db.execute(select(MemoryTombstone).where(MemoryTombstone.memory_id == memory_id))
            ).scalars().first()
            if tombstone is not None:
                return False
            if hashlib.sha256(memory.content.encode("utf-8")).hexdigest() != content_digest:
                return False
            try:
                metadata = json.loads(memory.metadata_json or "{}")
            except (TypeError, ValueError):
                # This helper is a boolean admission gate.  Returning the
                # diagnostic string here would be truthy and could let an
                # accepted proposal survive a malformed canonical row.
                return False
            provenance = metadata.get("work_board_provenance") if isinstance(metadata, dict) else None
            if not isinstance(provenance, dict):
                return False
            if proposal_id and provenance.get("proposal_id") != proposal_id:
                return False
            if (
                provenance.get("owner_principal_id") != normalized_actor
                or provenance.get("owner_session_id") != normalized_owner
            ):
                return False
            if source_context_digest and provenance.get("source_context_digest") != source_context_digest:
                return False
            linked_proposal = None
            if decision_effect is None or memory_scope is None or source_binding is None:
                if not proposal_id:
                    return False
                linked_proposal = (
                    await db.execute(
                        select(MemoryProposal).where(
                            MemoryProposal.proposal_id == proposal_id,
                            MemoryProposal.status == MemoryProposalStatus.accepted,
                        )
                    )
                ).scalars().first()
                if linked_proposal is None:
                    return False
                decision_effect = linked_proposal.decision_effect
                try:
                    memory_scope = json.loads(linked_proposal.memory_scope_json or "{}")
                except (TypeError, ValueError):
                    return False
                if source_binding is None:
                    source_binding = linked_proposal
            if not _m5_selection_binding_matches(
                provenance,
                proposal_id=proposal_id,
                accepted_content_digest=content_digest,
                decision_effect=decision_effect,
                memory_scope=memory_scope,
                source_binding=source_binding,
            ):
                return False
            return True

        async def _m5_memory_selection_binding_state(
            db,
            *,
            memory_id: str | None,
            proposal_id: str,
            content_digest: str | None,
            decision_effect: Any,
            memory_scope: Any,
            source_binding: Any,
        ) -> bool | str | None:
            """Return canonical selection binding state for restore diagnostics.

            ``None`` means the canonical memory row is unavailable.  ``"mismatch"``
            means a row exists but its accepted selection binding disagrees;
            ``"unverifiable"`` means its keyed binding is absent or cannot be
            checked with the current server key.  These distinctions let
            restore keep tombstone/missing-row behavior while quarantining a
            forged or legacy accepted choice as blocked.
            """

            if not memory_id:
                return False
            memory = (
                await db.execute(select(Memory).where(Memory.id == memory_id))
            ).scalars().first()
            if memory is None:
                return None
            if str(memory.source_session_id or "").strip() != normalized_owner:
                return None
            if _resolve_canonical_memory_deletion_marker(memory) is not None:
                return None
            if (
                await db.execute(
                    select(MemoryTombstone).where(MemoryTombstone.memory_id == memory_id)
                )
            ).scalars().first() is not None:
                return None
            try:
                metadata = json.loads(memory.metadata_json or "{}")
            except (TypeError, ValueError):
                return "unverifiable"
            provenance = metadata.get("work_board_provenance") if isinstance(metadata, dict) else None
            if _m5_selection_binding_matches(
                provenance,
                proposal_id=proposal_id,
                accepted_content_digest=content_digest,
                decision_effect=decision_effect,
                memory_scope=memory_scope,
                source_binding=source_binding,
            ):
                return True
            return _m5_selection_binding_failure_reason(
                provenance,
                proposal_id=proposal_id,
                accepted_content_digest=content_digest,
                decision_effect=decision_effect,
                memory_scope=memory_scope,
                source_binding=source_binding,
            )

        async with self._canonical_memory_lock:
            async with get_session() as db:
                await _begin_canonical_write(db)
                current_tombstone_result = await db.execute(select(MemoryTombstone))
                current_tombstones = current_tombstone_result.scalars().all()
                current_by_memory = {
                    tombstone.memory_id: tombstone for tombstone in current_tombstones
                }
                current_by_id = {tombstone.id: tombstone for tombstone in current_tombstones}
                # Rollback is a canonical operator decision, but unlike a
                # deletion it is represented by the M5 proposal/memory
                # projections and their audit event.  Keep those markers as
                # restore barriers so a public archive rehash cannot turn a
                # rolled-back decision back into an active one.
                rolled_back_memory_ids: set[str] = set()
                rolled_back_proposal_ids: set[str] = set()
                archive_rollback_proposal_ids: set[str] = set()
                archive_unverifiable_rollback_proposal_ids: set[str] = set()
                archive_rollback_markers: dict[str, dict[str, Any]] = {}
                current_rolled_back_proposals = (
                    await db.execute(
                        select(MemoryProposal).where(
                            MemoryProposal.owner_principal_id == normalized_actor,
                            MemoryProposal.owner_session_id == normalized_owner,
                            MemoryProposal.status == MemoryProposalStatus.rolled_back,
                        )
                    )
                ).scalars().all()
                for proposal in current_rolled_back_proposals:
                    rolled_back_proposal_ids.add(proposal.proposal_id)
                    if proposal.accepted_memory_id:
                        rolled_back_memory_ids.add(proposal.accepted_memory_id)
                rollback_audits = (
                    await db.execute(
                        select(AuditEvent).where(
                            AuditEvent.actor == normalized_actor,
                            AuditEvent.session_id == normalized_owner,
                            AuditEvent.event_type == "memory_learning_rolled_back",
                        )
                    )
                ).scalars().all()
                for audit in rollback_audits:
                    try:
                        audit_details = json.loads(audit.details_json or "{}")
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(audit_details, dict):
                        continue
                    audit_proposal_id = audit_details.get("proposal_id")
                    audit_memory_id = audit_details.get("accepted_memory_id")
                    if isinstance(audit_proposal_id, str) and audit_proposal_id.strip():
                        rolled_back_proposal_ids.add(audit_proposal_id.strip())
                    if isinstance(audit_memory_id, str) and audit_memory_id.strip():
                        rolled_back_memory_ids.add(audit_memory_id.strip())
                archive_tombstones_applied = False
                for candidate in normalized_tombstones:
                    memory = (
                        await db.execute(
                            select(Memory).where(Memory.id == candidate["memory_id"])
                        )
                    ).scalars().first()
                    if memory is None:
                        raise ValueError(
                            f"memory restore tombstone {candidate['memory_id']} has no canonical row"
                        )
                    memory_owner = str(memory.source_session_id or "").strip()
                    if not memory_owner:
                        raise PermissionError(
                            f"memory restore tombstone {candidate['memory_id']} has no owner session"
                        )
                    if memory_owner != normalized_owner:
                        raise PermissionError(
                            f"memory restore tombstone {candidate['memory_id']} belongs to another owner session"
                        )
                    existing_by_id = current_by_id.get(candidate["id"])
                    if existing_by_id is not None and existing_by_id.memory_id != candidate["memory_id"]:
                        raise ValueError(
                            f"memory restore tombstone id {candidate['id']} belongs to another memory"
                        )
                    tombstone = current_by_memory.get(candidate["memory_id"])
                    if tombstone is None:
                        tombstone = MemoryTombstone(**candidate)
                        db.add(tombstone)
                        await db.flush()
                        current_by_memory[candidate["memory_id"]] = tombstone
                        current_by_id[tombstone.id] = tombstone
                        applied_tombstone_ids.append(tombstone.id)
                    await _redact_memory_for_tombstone(db, memory, tombstone)
                    archive_tombstones_applied = True
                if archive_tombstones_applied:
                    await db.execute(
                        update(MemorySnapshot)
                        .values(content="", source_hash=None, updated_at=_now())
                    )
                    await db.flush()
                tombstoned_ids = set(current_by_memory)
                proposal_archive_by_id = {
                    candidate["proposal_id"]: candidate
                    for candidate in normalized_m5_proposals
                }
                for record in normalized_records:
                    memory_id = record["id"]
                    existing = (
                        await db.execute(select(Memory).where(Memory.id == memory_id))
                    ).scalars().first()
                    current_rollback_proposal_id = (
                        _m5_rollback_proposal_id_from_memory(existing)
                        if existing is not None
                        else None
                    )
                    if current_rollback_proposal_id:
                        rolled_back_memory_ids.add(memory_id)
                        rolled_back_proposal_ids.add(current_rollback_proposal_id)
                    archive_rollback_marker = _m5_rollback_marker_from_memory(record)
                    archive_rollback_proposal_id = (
                        _m5_rollback_proposal_id_from_memory(record)
                        if archive_rollback_marker is not None
                        else None
                    )
                    try:
                        record_metadata = json.loads(record["metadata_json"] or "{}")
                    except (TypeError, ValueError):
                        record_metadata = {}
                    record_provenance = (
                        record_metadata.get("work_board_provenance")
                        if isinstance(record_metadata, dict)
                        else None
                    )
                    if archive_rollback_proposal_id is None and isinstance(record_provenance, dict):
                        lifecycle_proposal_id = record_provenance.get("proposal_id")
                        if isinstance(lifecycle_proposal_id, str) and lifecycle_proposal_id.strip():
                            archive_rollback_proposal_id = lifecycle_proposal_id.strip()
                    rollback_marker_state = "absent"
                    if archive_rollback_proposal_id and archive_rollback_marker is not None:
                        rollback_marker_state = _m5_rollback_marker_state(
                            record,
                            memory_id=memory_id,
                            proposal_id=archive_rollback_proposal_id,
                            accepted_content_digest=hashlib.sha256(
                                record["content"].encode("utf-8")
                            ).hexdigest(),
                            owner_principal_id=normalized_actor,
                            owner_session_id=normalized_owner,
                        )
                    proposal_archive = proposal_archive_by_id.get(archive_rollback_proposal_id or "")
                    proposal_digest = str(
                        proposal_archive.get("accepted_memory_content_digest") or ""
                    ).strip().lower() if proposal_archive else ""
                    record_digest = hashlib.sha256(record["content"].encode("utf-8")).hexdigest()
                    linked_rollback = bool(
                        proposal_archive
                        and proposal_archive.get("accepted_memory_id") == memory_id
                        and proposal_digest == record_digest
                    )
                    lifecycle_state = (
                        _m5_rollback_lifecycle_state(
                            record_provenance,
                            proposal_id=archive_rollback_proposal_id or "",
                            accepted_content_digest=record_digest,
                            owner_principal_id=normalized_actor,
                            owner_session_id=normalized_owner,
                        )
                        if linked_rollback
                        else "unverifiable"
                        if isinstance(record_provenance, dict)
                        and record_provenance.get("lifecycle_state") == "rolled_back"
                        else "absent"
                    )
                    if rollback_marker_state == "valid" or lifecycle_state == "valid":
                        # Either signed record can preserve a terminal rollback.
                        # The selection signature remains authoritative even if
                        # an archive editor removes the separate marker and
                        # recomputes the public envelope hashes.
                        if isinstance(archive_rollback_proposal_id, str) and archive_rollback_proposal_id:
                            archive_rollback_proposal_ids.add(archive_rollback_proposal_id)
                            if rollback_marker_state == "valid":
                                archive_rollback_markers[archive_rollback_proposal_id] = dict(
                                    archive_rollback_marker or {}
                                )
                            else:
                                provenance_map = record_provenance if isinstance(record_provenance, dict) else {}
                                archive_rollback_markers[archive_rollback_proposal_id] = {
                                    "rollback_at": provenance_map.get("lifecycle_at"),
                                    "rollback_reason": provenance_map.get("lifecycle_reason"),
                                }
                        record["status"] = MemoryStatus.archived
                    elif (
                        rollback_marker_state == "unverifiable"
                        or lifecycle_state in {"mismatch", "unverifiable"}
                    ):
                        # An unverifiable rollback projection must not restore
                        # as active. Keep the record quarantined for explicit
                        # source verification and a fresh operator decision.
                        archive_unverifiable_rollback_proposal_ids.add(
                            archive_rollback_proposal_id or ""
                        )
                        if memory_id not in m5_rollback_quarantined_memory_ids:
                            m5_rollback_quarantined_memory_ids.append(memory_id)
                        continue
                    # A structurally complete active-key marker with a bad
                    # MAC is a public-archive forgery. Ignore it when the
                    # signed accepted-memory lifecycle remains active.
                    if memory_id in tombstoned_ids or memory_id in rolled_back_memory_ids:
                        suppressed_ids.append(memory_id)
                        continue
                    if existing is not None and _resolve_canonical_memory_deletion_marker(existing) is not None:
                        suppressed_ids.append(memory_id)
                        continue
                    if existing is not None:
                        existing_owner = str(existing.source_session_id or "").strip()
                        if existing_owner != normalized_owner:
                            # A same-ID archive record cannot claim or replace
                            # a row owned by another session (including an
                            # unbound legacy row).  Quarantine it in the
                            # restore receipt and leave its content, owner,
                            # timestamps, and provenance untouched.
                            owner_conflict_ids.append(memory_id)
                            continue
                        existing_updated_at = _normalize_utc_timestamp(existing.updated_at)
                        incoming_updated_at = _normalize_utc_timestamp(record["updated_at"])
                        if (
                            existing_updated_at is not None
                            and incoming_updated_at is not None
                            and existing_updated_at >= incoming_updated_at
                        ):
                            conflict_ids.append(memory_id)
                            continue
                        existing.content = record["content"]
                        existing.category = record["category"]
                        existing.kind = record["kind"]
                        existing.summary = record["summary"]
                        existing.confidence = record["confidence"]
                        existing.importance = record["importance"]
                        existing.reinforcement = record["reinforcement"]
                        existing.status = record["status"]
                        existing.subject_entity_id = record["subject_entity_id"]
                        existing.project_entity_id = record["project_entity_id"]
                        existing.source_session_id = record["source_session_id"]
                        existing.embedding_id = record["embedding_id"]
                        existing.scope_key = record["scope_key"]
                        existing.metadata_json = record["metadata_json"]
                        existing_created_at = _normalize_utc_timestamp(existing.created_at)
                        incoming_created_at = _normalize_utc_timestamp(record["created_at"])
                        if existing_created_at is None:
                            if incoming_created_at is not None:
                                existing.created_at = incoming_created_at
                        elif incoming_created_at is not None:
                            existing.created_at = min(existing_created_at, incoming_created_at)
                        if incoming_updated_at is not None:
                            existing.updated_at = incoming_updated_at
                        existing.last_confirmed_at = record["last_confirmed_at"]
                        db.add(existing)
                    else:
                        db.add(
                            Memory(
                                id=memory_id,
                                content=record["content"],
                                category=record["category"],
                                kind=record["kind"],
                                summary=record["summary"],
                                confidence=record["confidence"],
                                importance=record["importance"],
                                reinforcement=record["reinforcement"],
                                status=record["status"],
                                subject_entity_id=record["subject_entity_id"],
                                project_entity_id=record["project_entity_id"],
                                source_session_id=record["source_session_id"],
                                embedding_id=record["embedding_id"],
                                scope_key=record["scope_key"],
                                metadata_json=record["metadata_json"],
                                created_at=record["created_at"],
                                updated_at=record["updated_at"],
                                last_confirmed_at=record["last_confirmed_at"],
                            )
                        )
                    await db.flush()
                    restored_ids.append(memory_id)
                    for source in record["sources"]:
                        if source["id"]:
                            existing_source_id = (
                                await db.execute(
                                    select(MemorySource).where(MemorySource.id == source["id"])
                                )
                            ).scalars().first()
                            if existing_source_id is not None:
                                if existing_source_id.memory_id != memory_id:
                                    raise ValueError(
                                        f"memory restore source id {source['id']} belongs to another memory"
                                    )
                                continue
                        duplicate_statement = select(MemorySource).where(
                            MemorySource.memory_id == memory_id,
                            MemorySource.source_type == source["source_type"],
                            MemorySource.source_session_id == source["source_session_id"],
                            MemorySource.source_message_id == source["source_message_id"],
                        )
                        duplicate = (await db.execute(duplicate_statement)).scalars().first()
                        if duplicate is not None:
                            continue
                        db.add(
                            _build_memory_source(
                                **({"id": source["id"]} if source["id"] else {}),
                                memory_id=memory_id,
                                source_type=source["source_type"],
                                source_session_id=source["source_session_id"],
                                source_message_id=source["source_message_id"],
                                snippet=source["snippet"],
                                **(
                                    {"created_at": source["created_at"]}
                                    if source["created_at"] is not None
                                    else {}
                                ),
                            )
                        )
                        source_count += 1
                    await db.flush()

                # An accepted proposal is only a recoverable decision source
                # when its original verified source has an authenticated
                # baseline receipt in the same archive.  Public envelope
                # hashes do not authenticate this relationship, so validate it
                # before any proposal can be inserted.
                proposal_by_id = {
                    candidate["proposal_id"]: candidate
                    for candidate in normalized_m5_proposals
                }
                # Receipt bindings describe the accepted source journey.  A
                # restore may quarantine or roll back its proposal projection,
                # but that lifecycle mutation must not invalidate the
                # independently authenticated source-baseline receipt needed
                # for explicit re-verification.
                proposal_binding_by_id: dict[str, dict[str, Any]] = {}
                for candidate in normalized_m5_proposals:
                    binding_candidate = dict(candidate)
                    if binding_candidate["status"] in {
                        MemoryProposalStatus.blocked,
                        MemoryProposalStatus.rolled_back,
                    }:
                        binding_candidate["status"] = MemoryProposalStatus.accepted
                    proposal_binding_by_id[candidate["proposal_id"]] = binding_candidate
                source_baseline_state: dict[str, str] = {}
                for receipt_candidate in normalized_m5_receipts:
                    if (
                        receipt_candidate["receipt_stage"]
                        is not WorkBoardDecisionReceiptStage.source_baseline
                        or not receipt_candidate["source_proposal_id"]
                    ):
                        continue
                    proposal_candidate = proposal_by_id.get(
                        receipt_candidate["source_proposal_id"]
                    )
                    state = "unverifiable"
                    if proposal_candidate is not None:
                        binding_proposal_candidate = proposal_binding_by_id.get(
                            receipt_candidate["source_proposal_id"],
                            proposal_candidate,
                        )
                        if not _m5_receipt_integrity_matches(receipt_candidate):
                            state = "unverifiable"
                        elif not _m5_receipt_binding_matches(
                            receipt_candidate,
                            binding_proposal_candidate,
                        ):
                            state = "mismatch"
                        elif (
                            receipt_candidate["decision_status"]
                            is WorkBoardDecisionStatus.blocked
                        ):
                            state = "unverifiable"
                        else:
                            state = "valid"
                    previous_state = source_baseline_state.get(
                        receipt_candidate["source_proposal_id"]
                    )
                    if previous_state != "valid":
                        source_baseline_state[receipt_candidate["source_proposal_id"]] = state

                # Restore only the content-free M5 projections.  Raw proposal
                # text/provenance/source bodies are intentionally absent.  A
                # bounded matching scope and safe evidence identifiers may be
                # restored after validation.
                for candidate in normalized_m5_proposals:
                    proposal_state_before = {
                        field: candidate[field]
                        for field in (
                            "status",
                            "reason_code",
                            "recovery_action",
                            "rollback_by_principal_id",
                            "rollback_by_session_id",
                            "rollback_at",
                            "rollback_reason",
                        )
                    }
                    rollback_authoritative = candidate["proposal_id"] in (
                        rolled_back_proposal_ids | archive_rollback_proposal_ids
                    )
                    rollback_unverifiable = candidate["proposal_id"] in (
                        archive_unverifiable_rollback_proposal_ids
                    )
                    if rollback_authoritative:
                        # Keep a canonical rollback terminal.  A public archive
                        # can change the enum and rebuild its hashes, but it
                        # cannot override the current proposal/memory marker or
                        # the rollback audit event.
                        candidate["status"] = MemoryProposalStatus.rolled_back
                        candidate["reason_code"] = "rolled_back"
                        candidate["recovery_action"] = "none"
                        archive_marker = archive_rollback_markers.get(candidate["proposal_id"])
                        if archive_marker is not None:
                            candidate["rollback_by_principal_id"] = normalized_actor
                            candidate["rollback_by_session_id"] = normalized_owner
                            candidate["rollback_at"] = _parse_recovery_timestamp(
                                archive_marker.get("rollback_at"),
                                field_name="work_board_rollback.rollback_at",
                            )
                            candidate["rollback_reason"] = str(archive_marker.get("rollback_reason") or "")
                    elif rollback_unverifiable:
                        if candidate["privacy_state"] is MemoryProposalPrivacyState.redacted:
                            m5_suppressed_proposal_ids.append(candidate["proposal_id"])
                            continue
                        candidate["status"] = MemoryProposalStatus.blocked
                        candidate["reason_code"] = "rollback_binding_unverifiable"
                        candidate["recovery_action"] = "verify_source_and_reaccept"
                        if candidate["proposal_id"] not in m5_blocked_proposal_ids:
                            m5_blocked_proposal_ids.append(candidate["proposal_id"])
                    elif candidate["status"] is MemoryProposalStatus.accepted:
                        if candidate["privacy_state"] is MemoryProposalPrivacyState.redacted:
                            m5_suppressed_proposal_ids.append(candidate["proposal_id"])
                            continue
                        baseline_state = source_baseline_state.get(candidate["proposal_id"])
                        selection_binding_state: bool | str | None
                        if baseline_state != "valid":
                            candidate["status"] = MemoryProposalStatus.blocked
                            candidate["reason_code"] = {
                                None: "source_baseline_missing",
                                "mismatch": "source_baseline_binding_mismatch",
                                "unverifiable": "source_baseline_integrity_unverifiable",
                            }.get(
                                baseline_state,
                                "source_baseline_integrity_unverifiable",
                            )
                            candidate["recovery_action"] = "verify_source_and_reaccept"
                            m5_blocked_proposal_ids.append(candidate["proposal_id"])
                            # Without an authenticated source baseline there is
                            # no verified journey to recover, even if the
                            # accepted memory row itself is still present.
                            binding_active = False
                            selection_binding_state = "unverifiable"
                        elif candidate["proposal_id"] in unverifiable_receipt_proposal_ids:
                            candidate["status"] = MemoryProposalStatus.blocked
                            candidate["reason_code"] = "receipt_integrity_unverifiable"
                            candidate["recovery_action"] = "verify_source_and_reaccept"
                            m5_blocked_proposal_ids.append(candidate["proposal_id"])
                            # The source receipt is not trustworthy enough to
                            # allow this proposal to become a decision source.
                            # Keep the projection visible for re-review.
                            binding_active = False
                            selection_binding_state = "unverifiable"
                        else:
                            binding_active = None
                            selection_binding_state = None
                        selection_scope = None
                        try:
                            selection_scope = json.loads(candidate["memory_scope_json"] or "{}")
                        except (TypeError, ValueError):
                            selection_scope = None
                        if binding_active is None:
                            binding_active = await _m5_memory_binding_is_active(
                                db,
                                memory_id=candidate["accepted_memory_id"],
                                content_digest=candidate["accepted_memory_content_digest"],
                                proposal_id=candidate["proposal_id"],
                                source_context_digest=candidate["source_context_digest"],
                                decision_effect=candidate["decision_effect"],
                                memory_scope=selection_scope,
                                source_binding=candidate,
                            )
                        if not binding_active:
                            if selection_binding_state is None:
                                selection_binding_state = await _m5_memory_selection_binding_state(
                                    db,
                                    memory_id=candidate["accepted_memory_id"],
                                    proposal_id=candidate["proposal_id"],
                                    content_digest=candidate["accepted_memory_content_digest"],
                                    decision_effect=candidate["decision_effect"],
                                    memory_scope=selection_scope,
                                    source_binding=candidate,
                                )
                            if selection_binding_state in {"mismatch", "unverifiable", False}:
                                # A present row with a failed selection MAC is
                                # historical data, not an active memory. Keep
                                # it visible for operator recovery while
                                # ensuring general memory queries cannot treat
                                # a rehashed archive as an accepted decision.
                                candidate["status"] = MemoryProposalStatus.blocked
                                invalid_memory = (
                                    await db.execute(
                                        select(Memory).where(
                                            Memory.id == candidate["accepted_memory_id"]
                                        )
                                    )
                                ).scalars().first()
                                if (
                                    invalid_memory is not None
                                    and invalid_memory.source_session_id == normalized_owner
                                    and _resolve_canonical_memory_deletion_marker(invalid_memory) is None
                                ):
                                    invalid_memory.status = MemoryStatus.archived
                                    invalid_memory.updated_at = _now()
                                    db.add(invalid_memory)
                                if (
                                    candidate["proposal_id"] not in unverifiable_receipt_proposal_ids
                                    and baseline_state == "valid"
                                ):
                                    candidate["reason_code"] = (
                                        "accepted_memory_binding_unverifiable"
                                        if selection_binding_state == "unverifiable"
                                        else "accepted_memory_binding_mismatch"
                                    )
                                    candidate["recovery_action"] = (
                                        "verify_source_and_reaccept"
                                        if selection_binding_state == "unverifiable"
                                        else "request_verified_proposal_again"
                                    )
                                if candidate["proposal_id"] not in m5_blocked_proposal_ids:
                                    m5_blocked_proposal_ids.append(candidate["proposal_id"])
                            else:
                                m5_suppressed_proposal_ids.append(candidate["proposal_id"])
                            # A missing/tombstoned memory keeps the existing
                            # suppression behavior; a present mismatched row
                            # stays archived until source review and acceptance.
                            if selection_binding_state not in {"mismatch", "unverifiable", False}:
                                continue
                    elif candidate["status"] is MemoryProposalStatus.blocked:
                        m5_blocked_proposal_ids.append(candidate["proposal_id"])
                    if any(
                        candidate[field] != previous
                        for field, previous in proposal_state_before.items()
                    ):
                        candidate["revision"] = max(1, int(candidate["revision"] or 0)) + 1
                        candidate["updated_at"] = _now()
                    existing_proposal = (
                        await db.execute(
                            select(MemoryProposal).where(
                                MemoryProposal.proposal_id == candidate["proposal_id"]
                            )
                        )
                    ).scalars().first()
                    if existing_proposal is not None:
                        if (
                            existing_proposal.owner_principal_id != normalized_actor
                            or existing_proposal.owner_session_id != normalized_owner
                        ):
                            m5_owner_conflict_ids.append(candidate["proposal_id"])
                        elif existing_proposal.request_binding_digest != candidate["request_binding_digest"]:
                            m5_proposal_conflict_ids.append(candidate["proposal_id"])
                        else:
                            m5_proposal_conflict_ids.append(candidate["proposal_id"])
                        continue
                    if (
                        candidate["preview_text_digest"]
                        and candidate["status"]
                        not in {MemoryProposalStatus.blocked, MemoryProposalStatus.expired}
                    ):
                        duplicate_preview = (
                            await db.execute(
                                select(MemoryProposal).where(
                                    MemoryProposal.owner_principal_id == normalized_actor,
                                    MemoryProposal.owner_session_id == normalized_owner,
                                    MemoryProposal.source_task_id == candidate["source_task_id"],
                                    MemoryProposal.source_attempt_id == candidate["source_attempt_id"],
                                    MemoryProposal.preview_text_digest == candidate["preview_text_digest"],
                                    col(MemoryProposal.status).notin_(
                                        [MemoryProposalStatus.blocked, MemoryProposalStatus.expired]
                                    ),
                                )
                            )
                        ).scalars().first()
                        if duplicate_preview is not None:
                            m5_proposal_conflict_ids.append(candidate["proposal_id"])
                            continue
                    if candidate["status"] is MemoryProposalStatus.no_learning:
                        duplicate_no_learning = (
                            await db.execute(
                                select(MemoryProposal).where(
                                    MemoryProposal.owner_principal_id == normalized_actor,
                                    MemoryProposal.owner_session_id == normalized_owner,
                                    MemoryProposal.source_task_id == candidate["source_task_id"],
                                    MemoryProposal.source_attempt_id == candidate["source_attempt_id"],
                                    MemoryProposal.status == MemoryProposalStatus.no_learning,
                                )
                            )
                        ).scalars().first()
                        if duplicate_no_learning is not None:
                            m5_proposal_conflict_ids.append(candidate["proposal_id"])
                            continue
                    db.add(MemoryProposal(**candidate))
                    await db.flush()
                    m5_restored_proposal_ids.append(candidate["proposal_id"])

                # A recovery child is eligible only while its blocked/expired
                # source proposal is present and the complete recovery link
                # still authenticates. Validate after the proposal batch so
                # archive ordering cannot affect the result.
                from src.memory.m5 import _m5_authenticated_recovery_link

                for candidate in normalized_m5_proposals:
                    if (
                        candidate["proposal_id"] not in m5_restored_proposal_ids
                        or not candidate["recovered_from_proposal_id"]
                    ):
                        continue
                    recovered = (
                        await db.execute(
                            select(MemoryProposal).where(
                                MemoryProposal.proposal_id == candidate["proposal_id"],
                                MemoryProposal.owner_principal_id == normalized_actor,
                                MemoryProposal.owner_session_id == normalized_owner,
                            )
                        )
                    ).scalars().first()
                    if recovered is None or recovered.status is not MemoryProposalStatus.accepted:
                        continue
                    recovery_parent = (
                        await db.execute(
                            select(MemoryProposal).where(
                                MemoryProposal.proposal_id
                                == recovered.recovered_from_proposal_id,
                                MemoryProposal.owner_principal_id == normalized_actor,
                                MemoryProposal.owner_session_id == normalized_owner,
                            )
                        )
                    ).scalars().first()
                    recovered_memory = (
                        await db.execute(
                            select(Memory).where(Memory.id == recovered.accepted_memory_id)
                        )
                    ).scalars().first()
                    if (
                        recovery_parent is not None
                        and recovered_memory is not None
                        and _m5_authenticated_recovery_link(
                            recovery_parent,
                            recovered,
                            recovered_memory,
                        )
                    ):
                        continue
                    recovered.status = MemoryProposalStatus.blocked
                    recovered.reason_code = "recovery_parent_binding_mismatch"
                    recovered.recovery_action = "request_verified_proposal_again"
                    recovered.revision = int(recovered.revision or 0) + 1
                    recovered.updated_at = _now()
                    db.add(recovered)
                    if (
                        recovered_memory is not None
                        and recovered_memory.source_session_id == normalized_owner
                        and recovered_memory.status is MemoryStatus.active
                        and _resolve_canonical_memory_deletion_marker(recovered_memory) is None
                    ):
                        recovered_memory.status = MemoryStatus.archived
                        recovered_memory.updated_at = _now()
                        db.add(recovered_memory)
                    if recovered.proposal_id not in m5_blocked_proposal_ids:
                        m5_blocked_proposal_ids.append(recovered.proposal_id)
                    await db.flush()

                for candidate in normalized_m5_receipts:
                    receipt_candidate = dict(candidate)
                    receipt_state_before = {
                        field: receipt_candidate[field]
                        for field in ("decision_status", "admission_status", "reason")
                    }
                    receipt_integrity_valid = _m5_receipt_integrity_matches(receipt_candidate)
                    linked_proposal = None
                    if receipt_candidate["source_proposal_id"]:
                        linked_proposal = (
                            await db.execute(
                                select(MemoryProposal).where(
                                    MemoryProposal.proposal_id == receipt_candidate["source_proposal_id"],
                                    MemoryProposal.owner_principal_id == normalized_actor,
                                    MemoryProposal.owner_session_id == normalized_owner,
                                )
                            )
                        ).scalars().first()
                    binding_proposal: dict[str, Any] | MemoryProposal | None = linked_proposal
                    if receipt_candidate["source_proposal_id"]:
                        binding_proposal = proposal_binding_by_id.get(
                            receipt_candidate["source_proposal_id"],
                            binding_proposal,
                        )
                    if not receipt_integrity_valid:
                        receipt_candidate["decision_status"] = WorkBoardDecisionStatus.blocked
                        receipt_candidate["admission_status"] = WorkBoardDecisionAdmissionStatus.blocked
                        receipt_candidate["reason"] = "receipt_integrity_unverifiable"
                        _mark_m5_receipt_blocked(receipt_candidate["receipt_id"])
                    elif not _m5_receipt_binding_matches(receipt_candidate, binding_proposal):
                        receipt_candidate["decision_status"] = WorkBoardDecisionStatus.blocked
                        receipt_candidate["admission_status"] = WorkBoardDecisionAdmissionStatus.blocked
                        receipt_candidate["reason"] = "receipt_binding_mismatch"
                        _mark_m5_receipt_blocked(receipt_candidate["receipt_id"])
                    elif (
                        receipt_candidate["receipt_stage"]
                        is WorkBoardDecisionReceiptStage.later_comparison
                        and receipt_candidate["source_proposal_id"]
                        and (
                        linked_proposal is None
                            or linked_proposal.status
                            in {
                                MemoryProposalStatus.blocked,
                                MemoryProposalStatus.rolled_back,
                            }
                        )
                    ):
                        receipt_candidate["decision_status"] = WorkBoardDecisionStatus.blocked
                        receipt_candidate["admission_status"] = WorkBoardDecisionAdmissionStatus.blocked
                        receipt_candidate["reason"] = "source_proposal_unavailable_on_restore"
                        _mark_m5_receipt_blocked(receipt_candidate["receipt_id"])
                    if (
                        receipt_candidate["receipt_stage"]
                        is WorkBoardDecisionReceiptStage.later_comparison
                        and receipt_candidate["decision_status"]
                        is not WorkBoardDecisionStatus.blocked
                        and receipt_candidate["accepted_memory_id"]
                        and receipt_integrity_valid
                    ):
                        memory_available = await _m5_memory_binding_is_active(
                            db,
                            memory_id=receipt_candidate["accepted_memory_id"],
                            content_digest=receipt_candidate["accepted_memory_content_digest"],
                            proposal_id=receipt_candidate["source_proposal_id"],
                        )
                        if not memory_available:
                            receipt_candidate["decision_status"] = WorkBoardDecisionStatus.blocked
                            receipt_candidate["admission_status"] = WorkBoardDecisionAdmissionStatus.blocked
                            receipt_candidate["reason"] = "accepted_memory_unavailable_on_restore"
                            _mark_m5_receipt_blocked(receipt_candidate["receipt_id"])
                    receipt_mutated = any(
                        receipt_candidate[field] != previous
                        for field, previous in receipt_state_before.items()
                    )
                    if receipt_mutated:
                        receipt_candidate["revision"] = max(
                            1,
                            int(receipt_candidate["revision"] or 0),
                        ) + 1
                        receipt_candidate["updated_at"] = _now()
                    if receipt_integrity_valid and receipt_mutated:
                        # A valid receipt may be blocked by a current source or
                        # memory check during restore.  Seal that local,
                        # operator-visible state with the same server key.
                        try:
                            receipt_candidate["receipt_integrity_mac"] = _m5_receipt_integrity_mac(
                                receipt_candidate
                            )
                        except CapabilityJournalError:
                            receipt_candidate["receipt_integrity_mac"] = None
                    existing_receipt = (
                        await db.execute(
                            select(WorkBoardDecisionReceipt).where(
                                WorkBoardDecisionReceipt.receipt_id == receipt_candidate["receipt_id"]
                            )
                        )
                    ).scalars().first()
                    if existing_receipt is not None:
                        if (
                            existing_receipt.owner_principal_id != normalized_actor
                            or existing_receipt.owner_session_id != normalized_owner
                        ):
                            m5_owner_conflict_ids.append(receipt_candidate["receipt_id"])
                        else:
                            m5_receipt_conflict_ids.append(receipt_candidate["receipt_id"])
                        continue
                    duplicate_binding = (
                        await db.execute(
                            select(WorkBoardDecisionReceipt).where(
                                WorkBoardDecisionReceipt.receipt_binding_digest
                                == receipt_candidate["receipt_binding_digest"]
                            )
                        )
                    ).scalars().first()
                    if duplicate_binding is not None:
                        m5_receipt_conflict_ids.append(receipt_candidate["receipt_id"])
                        continue
                    db.add(WorkBoardDecisionReceipt(**receipt_candidate))
                    await db.flush()
                    m5_restored_receipt_ids.append(receipt_candidate["receipt_id"])
        reconciliation: dict[str, Any] = dict(
            await self.reconcile_memory_tombstones(owner_session_id=normalized_owner)
        )
        # A restored row redacted for a current tombstone may still have its
        # derived vector; remove it before reporting the restore (#1119).
        purge = await self.purge_pending_derived_vectors(owner_session_id=normalized_owner)
        reconciliation = {**reconciliation, DERIVED_VECTOR_PURGE_KEY: purge[DERIVED_VECTOR_PURGE_KEY]}
        if owner_conflict_ids:
            reconciliation = {
                **reconciliation,
                "status": "degraded",
                "reason": "memory restore encountered records owned by another session",
                "owner_conflict_count": len(owner_conflict_ids),
                "owner_conflict_memory_ids": owner_conflict_ids,
            }
        status = "ready" if reconciliation.get("status") == "ready" else "degraded_no_learning"
        no_learning_reason = (
            "memory restore owner conflicts require operator review"
            if owner_conflict_ids
            else (
                None
                if status == "ready"
                else "canonical tombstone ledger requires repair"
            )
        )
        return {
            "schema_version": _MEMORY_EXPORT_SCHEMA_VERSION,
            "status": status,
            "operator_status": "canonical_memory_restore_ready" if status == "ready" else "canonical_memory_restore_degraded",
            "no_learning_reason": no_learning_reason,
            "provenance": {
                "kind": "operator_memory_restore",
                "actor": normalized_actor,
                "source_role": source_role,
                "owner_session_id": normalized_owner,
            },
            "archive_hash": archive.get("export_hash"),
            "restored_memory_ids": restored_ids,
            "tombstone_suppressed_memory_ids": suppressed_ids,
            "newer_conflict_memory_ids": conflict_ids,
            "restored_count": len(restored_ids),
            "tombstone_suppressed_count": len(suppressed_ids),
            "newer_conflict_count": len(conflict_ids),
            "owner_conflict_memory_ids": owner_conflict_ids,
            "owner_conflict_count": len(owner_conflict_ids),
            "conflict_memory_ids": [*conflict_ids, *owner_conflict_ids],
            "conflict_count": len(conflict_ids) + len(owner_conflict_ids),
            "m5_restored_proposal_ids": m5_restored_proposal_ids,
            "m5_suppressed_proposal_ids": m5_suppressed_proposal_ids,
            "m5_blocked_proposal_ids": m5_blocked_proposal_ids,
            "m5_proposal_conflict_ids": m5_proposal_conflict_ids,
            "m5_restored_receipt_ids": m5_restored_receipt_ids,
            "m5_blocked_receipt_ids": m5_blocked_receipt_ids,
            "m5_receipt_conflict_ids": m5_receipt_conflict_ids,
            "m5_owner_conflict_ids": m5_owner_conflict_ids,
            "m5_rollback_quarantined_memory_ids": m5_rollback_quarantined_memory_ids,
            "m5_restored_proposal_count": len(m5_restored_proposal_ids),
            "m5_suppressed_proposal_count": len(m5_suppressed_proposal_ids),
            "m5_blocked_proposal_count": len(m5_blocked_proposal_ids),
            "m5_restored_receipt_count": len(m5_restored_receipt_ids),
            "m5_blocked_receipt_count": len(m5_blocked_receipt_ids),
            "restored_source_count": source_count,
            "applied_archive_tombstone_ids": applied_tombstone_ids,
            "current_tombstone_revision": await self.get_memory_tombstone_revision(
                owner_session_id=normalized_owner
            ),
            "reconciliation": reconciliation,
        }


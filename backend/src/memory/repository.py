"""Canonical memory repository facade composing focused read, mutation, M5, and recovery owners."""

from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import json
import logging
from typing import Any

from sqlmodel import col, select

from src.db.engine import get_session
from src.db.models import (
    Memory,
    MemoryEpisodeType,
    MemoryKind,
    MemorySource,
    MemoryStatus,
)
from src.extensions.capability_execution import (
    CapabilityJournalError,
    _effect_mac_key,
    _mac,
)
from src.memory.repository_core import (
    DERIVED_VECTOR_PURGE_COVERED,
    DERIVED_VECTOR_PURGE_KEY,
    DERIVED_VECTOR_PURGE_NOT_COVERED,
    DERIVED_VECTOR_PURGE_PENDING,
    DERIVED_VECTOR_PURGE_TOKEN_KEY,
    END_OF_DAY_REPORT_KIND,
    END_OF_DAY_REPORT_LIST_MAX,
    END_OF_DAY_REPORT_SCAN_CAP,
    END_OF_DAY_REPORT_SCHEMA,
    END_OF_DAY_REPORT_SOURCE_TOOL,
    MemorySourceWriteResult,
    MemoryTombstoneWriteResult,
    MemoryWriteResult,
    _CANONICAL_MEMORY_DELETE_ACTIONS,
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
    _MEMORY_RECORD_CONTENT_MAX,
    _MEMORY_RECORD_CURSOR_VERSION,
    _MEMORY_RECORD_DIGEST,
    _MEMORY_RECORD_EDGE_MAX,
    _MEMORY_RECORD_M5_SCOPE_MAX,
    _MEMORY_RECORD_M5_TEXT_MAX,
    _MEMORY_RECORD_PAGE_DEFAULT,
    _MEMORY_RECORD_PAGE_MAX,
    _MEMORY_RECORD_QUERY_MAX_LENGTH,
    _MEMORY_RECORD_REFERENCE,
    _MEMORY_RECORD_SAFE_PROVENANCE_FIELDS,
    _MEMORY_RECORD_SCAN_MAX_BATCHES,
    _MEMORY_RECORD_SNIPPET_MAX,
    _MEMORY_RECORD_SOURCE_MAX,
    _MEMORY_RECORD_SUMMARY_MAX,
    _TOMBSTONE_RECONCILIATION_SCOPE,
    _begin_canonical_write,
    _canonical_memory_deletion_marker,
    _canonical_memory_is_active,
    _canonical_memory_without_deletion_marker_clause,
    _canonical_memory_without_tombstone_clause,
    _coerce_enum,
    _derived_vector_purge_pending_clause,
    _memory_tombstone_revision,
    _metadata_json_field,
    _name_contains_requested_tokens,
    _normalize_entity_key,
    _normalize_entity_name,
    _normalize_utc_timestamp,
    _now,
    _ordinary_model_memory_clause,
    _parse_recovery_timestamp,
    _recovery_json_hash,
    _recovery_timestamp,
    _sqlite_json_object_path,
    end_of_day_report_metadata,
    is_end_of_day_report_episode,
    mark_derived_vector_purge_pending,
    tombstone_reconciliation_scope,
)
from src.memory.repository_m5 import (
    MemoryRepositoryM5Mixin,
    _M5_RECEIPT_INTEGRITY_FIELDS,
    _M5_RECOVERY_DIGEST,
    _M5_RECOVERY_ID,
    _M5_ROLLBACK_BINDING_SCHEMA_VERSION,
    _M5_SCOPE_KEYS,
    _M5_SCOPE_SCHEMA_VERSION,
    _M5_SELECTION_BINDING_SCHEMA_VERSION,
    _M5_SOURCE_EVIDENCE_LIMIT,
    _m5_correction_binding,
    _m5_export_enum,
    _m5_export_evidence_ids,
    _m5_export_source_evidence_ids,
    _m5_normalize_optional_digest,
    _m5_normalize_optional_id,
    _m5_normalize_owner,
    _m5_normalize_proposal_record,
    _m5_normalize_receipt_record,
    _m5_proposal_archive_payload,
    _m5_receipt_archive_payload,
    _m5_receipt_binding_digest,
    _m5_receipt_binding_matches,
    _m5_receipt_field,
    _m5_receipt_integrity_mac,
    _m5_receipt_integrity_matches,
    _m5_receipt_integrity_payload,
    _m5_receipt_source_matches_proposal,
    _m5_recovery_digest,
    _m5_recovery_enum,
    _m5_recovery_evidence_ids,
    _m5_recovery_id,
    _m5_recovery_int,
    _m5_recovery_scope,
    _m5_recovery_text,
    _m5_recovery_timestamp,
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
from src.memory.repository_mutations import MemoryRepositoryMutationsMixin
from src.memory.repository_reads import (
    MemoryRepositoryReadsMixin,
    _decode_memory_record_cursor,
    _encode_memory_record_cursor,
    _escape_memory_record_query,
    _load_memory_record_previews,
    _load_memory_record_source_previews,
    _load_memory_record_sources,
    _memory_record_bounded_text,
    _memory_record_digest,
    _memory_record_links,
    _memory_record_metadata,
    _memory_record_owner_validated_provenance,
    _memory_record_projection,
    _memory_record_redact,
    _memory_record_reference,
    _memory_record_safe_provenance,
    _memory_record_scope_statement,
    current_memory_record_summaries,
)
from src.memory.repository_recovery import (
    MemoryRepositoryRecoveryMixin,
    _archive_memory_payload,
    _bounded_recovery_float,
    _memory_export_artifact_payload,
    _memory_export_integrity_payload,
    _recovery_artifact_path,
    _recovery_authority,
    _write_recovery_artifact,
)


class MemoryRepository(
    MemoryRepositoryReadsMixin,
    MemoryRepositoryMutationsMixin,
    MemoryRepositoryM5Mixin,
    MemoryRepositoryRecoveryMixin,
):
    def __init__(self) -> None:
        self._scoped_memory_locks: dict[str, asyncio.Lock] = {}
        self._canonical_memory_lock = asyncio.Lock()
        self._last_purge_failure_signature: str | None = None

    @staticmethod
    def _normalize_memory_text(value: str | None) -> str:
        if not isinstance(value, str):
            return ""
        return " ".join(value.strip().lower().split())

    @staticmethod
    def _normalize_source_snippet(value: str | None) -> str | None:
        if not isinstance(value, str) or not value.strip():
            return None
        return " ".join(value.strip().split())[:240]

    def _get_scoped_memory_lock(
        self,
        *,
        kind: MemoryKind,
        scope: dict[str, Any],
    ) -> asyncio.Lock:
        key = json.dumps(
            {"kind": kind.value, "scope": scope},
            sort_keys=True,
            default=str,
        )
        lock = self._scoped_memory_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._scoped_memory_locks[key] = lock
        return lock

    @staticmethod
    def _scoped_memory_key(
        *,
        kind: MemoryKind,
        scope: dict[str, Any],
    ) -> str:
        return json.dumps(
            {"kind": kind.value, "scope": scope},
            sort_keys=True,
            default=str,
        )

    @staticmethod
    def _normalize_episode_kwargs(
        *,
        episode_type: MemoryEpisodeType | str,
        summary: str,
        content: str,
        session_id: str | None,
        source_message_id: str | None,
        source_tool_name: str | None,
        source_role: str | None,
        subject_entity_id: str | None,
        project_entity_id: str | None,
        salience: float,
        confidence: float,
        metadata: dict[str, Any] | None,
        observed_at: datetime | None,
    ) -> dict[str, Any]:
        normalized_summary = summary.strip()
        normalized_content = content.strip()
        if not normalized_summary:
            raise ValueError("summary must be non-empty")
        if not normalized_content:
            raise ValueError("content must be non-empty")
        normalized_episode_type = _coerce_enum(episode_type, MemoryEpisodeType)
        return {
            "session_id": session_id,
            "episode_type": normalized_episode_type,
            "summary": normalized_summary,
            "content": normalized_content,
            "source_message_id": source_message_id,
            "source_tool_name": source_tool_name,
            "source_role": source_role,
            "subject_entity_id": subject_entity_id,
            "project_entity_id": project_entity_id,
            "salience": salience,
            "confidence": confidence,
            "metadata_json": json.dumps(metadata or {}, sort_keys=True),
            "observed_at": observed_at or _now(),
        }

    async def purge_pending_derived_vectors(
        self,
        *,
        owner_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Remove forgotten memories' text from the lance vector store (#1119).

        Every memory whose canonical text was removed carries a durable
        ``derived_vector_purge: pending`` marker, written in the same
        transaction.  This removes the rows keyed by the memory id and by its
        ``embedding_id`` from every vector namespace, at rest, and only then
        marks them ``covered``.  A failure leaves the markers pending and
        reports ``not_covered``; the next purge picks them up.  The receipt
        carries no counts, so an owner-scoped call cannot observe another
        owner's activity.
        """

        normalized_owner = str(owner_session_id or "").strip()
        pending_clause = _derived_vector_purge_pending_clause()
        token_field = _metadata_json_field(f"$.{DERIVED_VECTOR_PURGE_TOKEN_KEY}")
        async with get_session() as db:
            statement = select(Memory.id, Memory.embedding_id, token_field).where(pending_clause)
            if normalized_owner:
                statement = statement.where(Memory.source_session_id == normalized_owner)
            pending = [
                (str(row[0]), str(row[1] or "").strip(), row[2])
                for row in (await db.execute(statement)).all()
            ]
        if not pending:
            return {DERIVED_VECTOR_PURGE_KEY: DERIVED_VECTOR_PURGE_COVERED}
        tokens = {memory_id: token for memory_id, _, token in pending}
        pending_ids = set(tokens)
        embedding_ids = {embedding_id for _, embedding_id, _ in pending if embedding_id}
        try:
            from src.memory import vector_store

            await asyncio.to_thread(
                vector_store.purge_memory_vectors,
                sorted(pending_ids | embedding_ids),
            )
        except Exception as exc:
            # Logged once per distinct failure (pending set and error), not on
            # every trigger that finds the same purge still failing.
            signature = hashlib.sha256(
                json.dumps([sorted(pending_ids), type(exc).__name__, str(exc)]).encode("utf-8")
            ).hexdigest()
            if signature != self._last_purge_failure_signature:
                self._last_purge_failure_signature = signature
                logging.getLogger(__name__).warning(
                    "derived vector purge failed; markers stay pending", exc_info=True
                )
            return {
                DERIVED_VECTOR_PURGE_KEY: DERIVED_VECTOR_PURGE_NOT_COVERED,
                "reason_code": "derived_vector_purge_failed",
            }
        async with get_session() as db:
            await _begin_canonical_write(db)
            rows = (
                await db.execute(
                    select(Memory).where(col(Memory.id).in_(pending_ids)).where(pending_clause)
                )
            ).scalars().all()
            still_pending = False
            for memory in rows:
                try:
                    metadata = json.loads(memory.metadata_json or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(metadata, dict):
                    continue
                if metadata.get(DERIVED_VECTOR_PURGE_TOKEN_KEY) != tokens.get(memory.id):
                    # Marked pending again after the read: this purge may
                    # predate a restored vector, so the row stays pending.
                    still_pending = True
                    continue
                metadata[DERIVED_VECTOR_PURGE_KEY] = DERIVED_VECTOR_PURGE_COVERED
                memory.metadata_json = json.dumps(metadata, sort_keys=True)
                db.add(memory)
            # ``add_memory`` deduplicates near-identical text onto one vector
            # row, so another active memory may have shared a purged row.  Its
            # semantic coverage decays to lexical recall until a re-index.
            shared = embedding_ids and (
                await db.execute(
                    select(Memory.id)
                    .where(col(Memory.embedding_id).in_(embedding_ids))
                    .where(col(Memory.id).not_in(pending_ids))
                    .where(Memory.status == MemoryStatus.active)
                    .limit(1)
                )
            ).first() is not None
            await db.flush()
        if shared:
            from src.memory.near_embedding_reindex import note_canonical_memory_change

            note_canonical_memory_change("near_tee_index_vector_purged")
        if still_pending:
            return {
                DERIVED_VECTOR_PURGE_KEY: DERIVED_VECTOR_PURGE_NOT_COVERED,
                "reason_code": "derived_vector_purge_marked_again",
            }
        return {DERIVED_VECTOR_PURGE_KEY: DERIVED_VECTOR_PURGE_COVERED}



memory_repository = MemoryRepository()

__all__ = [
    "CapabilityJournalError",
    "DERIVED_VECTOR_PURGE_COVERED",
    "DERIVED_VECTOR_PURGE_KEY",
    "DERIVED_VECTOR_PURGE_NOT_COVERED",
    "DERIVED_VECTOR_PURGE_PENDING",
    "DERIVED_VECTOR_PURGE_TOKEN_KEY",
    "END_OF_DAY_REPORT_KIND",
    "END_OF_DAY_REPORT_LIST_MAX",
    "END_OF_DAY_REPORT_SCAN_CAP",
    "END_OF_DAY_REPORT_SCHEMA",
    "END_OF_DAY_REPORT_SOURCE_TOOL",
    "MemoryRepository",
    "MemorySource",
    "MemorySourceWriteResult",
    "MemoryTombstoneWriteResult",
    "MemoryWriteResult",
    "current_memory_record_summaries",
    "end_of_day_report_metadata",
    "get_session",
    "is_end_of_day_report_episode",
    "mark_derived_vector_purge_pending",
    "memory_repository",
    "tombstone_reconciliation_scope",
]

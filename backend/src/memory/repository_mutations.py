"""Canonical memory writes, merges, tombstones, edges, episodes, and snapshots."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from typing import Any, cast

from sqlalchemy import func, or_, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from src.db.engine import bound_lock_wait, get_session
from src.db.models import (
    Memory,
    MemoryCategory,
    MemoryEdge,
    MemoryEdgeType,
    MemoryEntity,
    MemoryEntityType,
    MemoryEpisode,
    MemoryEpisodeType,
    MemoryKind,
    MemorySnapshot,
    MemorySnapshotKind,
    MemorySource,
    MemoryStatus,
    MemoryTombstone,
)
from src.memory.repository_core import (
    DERIVED_VECTOR_PURGE_KEY,
    DERIVED_VECTOR_PURGE_PENDING,
    MemorySourceWriteResult,
    MemoryTombstoneWriteResult,
    MemoryWriteResult,
    _CANONICAL_MEMORY_DELETE_CONTENT,
    _CANONICAL_MEMORY_DELETE_EXPORT_REASON,
    _CANONICAL_MEMORY_REDACTED_STATE,
    _EMPTY_TOMBSTONE_REVISION,
    _TOMBSTONE_RECONCILIATION_SCOPE,
    _MemoryRepositoryBase,
    _begin_canonical_write,
    _build_memory_source,
    _canonical_memory_without_tombstone_clause,
    _coerce_enum,
    _memory_tombstone_revision,
    _normalize_entity_key,
    _now,
    _recovery_timestamp,
    _resolve_canonical_memory_deletion_marker,
    _sqlite_json_object_path,
    mark_derived_vector_purge_pending,
)
from src.memory.repository_m5 import _m5_rollback_marker_from_memory

class MemoryRepositoryMutationsMixin(_MemoryRepositoryBase):
    """Transactional mutations for canonical memories, tombstones, edges, episodes, and snapshots."""

    async def get_or_create_entity(
        self,
        *,
        canonical_name: str,
        entity_type: MemoryEntityType | str = MemoryEntityType.person,
        aliases: list[str] | None = None,
    ) -> MemoryEntity:
        normalized_name = canonical_name.strip()
        if not normalized_name:
            raise ValueError("canonical_name must be non-empty")
        normalized_entity_type = _coerce_enum(entity_type, MemoryEntityType)
        canonical_key = _normalize_entity_key(normalized_name, normalized_entity_type)
        requested_aliases = sorted({alias.strip() for alias in aliases or [] if alias.strip()})

        async with get_session() as db:
            result = await db.execute(
                select(MemoryEntity)
                .where(MemoryEntity.canonical_key == canonical_key)
            )
            entity = result.scalars().first()
            if entity is None and requested_aliases:
                alias_candidates = (
                    await db.execute(
                        select(MemoryEntity).where(
                            MemoryEntity.entity_type == normalized_entity_type,
                            ~col(MemoryEntity.canonical_key).startswith("owner:"),
                        )
                    )
                ).scalars().all()
                requested_alias_keys = {_normalize_entity_key(alias, normalized_entity_type) for alias in requested_aliases}
                for candidate in alias_candidates:
                    candidate_keys = {_normalize_entity_key(candidate.canonical_name, normalized_entity_type)}
                    candidate_keys.update(
                        _normalize_entity_key(alias, normalized_entity_type)
                        for alias in json.loads(candidate.aliases_json or "[]")
                    )
                    if requested_alias_keys & candidate_keys or canonical_key in candidate_keys:
                        entity = candidate
                        break
            if entity is not None:
                updated_aliases = sorted(
                    {
                        alias.strip()
                        for alias in requested_aliases + json.loads(entity.aliases_json or "[]")
                        if alias.strip()
                    }
                )
                if updated_aliases != json.loads(entity.aliases_json or "[]"):
                    entity.aliases_json = json.dumps(updated_aliases)
                    entity.updated_at = _now()
                    db.add(entity)
                await db.flush()
                db.expunge(entity)
                return entity

            entity = MemoryEntity(
                canonical_key=canonical_key,
                canonical_name=normalized_name,
                entity_type=normalized_entity_type,
                aliases_json=json.dumps(requested_aliases),
            )
            db.add(entity)
            try:
                await db.flush()
            except IntegrityError:
                await db.rollback()
                result = await db.execute(
                    select(MemoryEntity).where(MemoryEntity.canonical_key == canonical_key)
                )
                entity = result.scalars().one()
            db.expunge(entity)
            return entity

    async def create_memory(
        self,
        *,
        content: str,
        category: MemoryCategory | str = MemoryCategory.fact,
        kind: MemoryKind | str = MemoryKind.fact,
        source_session_id: str | None = None,
        source_message_id: str | None = None,
        source_type: str = "session",
        source_snippet: str | None = None,
        summary: str | None = None,
        confidence: float = 0.5,
        importance: float = 0.5,
        reinforcement: float = 1.0,
        subject_entity_id: str | None = None,
        project_entity_id: str | None = None,
        embedding_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        status: MemoryStatus | str = MemoryStatus.active,
        last_confirmed_at: datetime | None = None,
        additional_sources: list[dict[str, str | None]] | None = None,
        supersedes_memory_id: str | None = None,
        supersedes_metadata: dict[str, Any] | None = None,
    ) -> MemoryWriteResult:
        normalized_content = content.strip()
        if not normalized_content:
            raise ValueError("content must be non-empty")
        normalized_category = _coerce_enum(category, MemoryCategory)
        normalized_kind = _coerce_enum(kind, MemoryKind)
        normalized_status = _coerce_enum(status, MemoryStatus)
        normalized_embedding_id = (
            embedding_id.strip()
            if isinstance(embedding_id, str) and embedding_id.strip()
            else None
        )
        normalized_source_type = source_type.strip() or "session"
        normalized_source_snippet = (
            " ".join(source_snippet.strip().split())[:240]
            if isinstance(source_snippet, str) and source_snippet.strip()
            else None
        )
        source_rows: list[dict[str, str | None]] = []
        if source_session_id or source_message_id:
            source_rows.append(
                {
                    "source_type": normalized_source_type,
                    "source_session_id": source_session_id,
                    "source_message_id": source_message_id,
                    "snippet": normalized_source_snippet,
                }
            )
        source_rows.extend(additional_sources or [])

        normalized_supersedes_memory_id = (
            str(supersedes_memory_id or "").strip() or None
        )
        async with get_session() as db:
            superseded_memory: Memory | None = None
            superseded_expected_metadata: str | None = None
            superseded_expected_status: MemoryStatus | None = None
            superseded_expected_updated_at: datetime | None = None
            if normalized_supersedes_memory_id is not None:
                await _begin_canonical_write(db)
                superseded_memory = (
                    await db.execute(
                        select(Memory).where(
                            Memory.id == normalized_supersedes_memory_id
                        )
                    )
                ).scalars().first()
                if superseded_memory is None:
                    raise ValueError(
                        f"Unknown memory id: {normalized_supersedes_memory_id}"
                    )
                tombstone = (
                    await db.execute(
                        select(MemoryTombstone).where(
                            MemoryTombstone.memory_id == normalized_supersedes_memory_id
                        )
                    )
                ).scalars().first()
                if tombstone is not None or _resolve_canonical_memory_deletion_marker(
                    superseded_memory
                ) is not None:
                    raise ValueError(
                        "cannot correct canonical memory after operator delete/export redaction"
                    )
                superseded_expected_metadata = superseded_memory.metadata_json
                superseded_expected_status = _coerce_enum(
                    superseded_memory.status, MemoryStatus
                )
                superseded_expected_updated_at = superseded_memory.updated_at

            metadata_map = dict(metadata or {})
            memory = Memory(
                content=normalized_content,
                category=normalized_category,
                kind=normalized_kind,
                summary=summary,
                confidence=confidence,
                importance=importance,
                reinforcement=reinforcement,
                status=normalized_status,
                subject_entity_id=subject_entity_id,
                project_entity_id=project_entity_id,
                source_session_id=source_session_id,
                embedding_id=normalized_embedding_id,
                metadata_json=json.dumps(metadata_map, sort_keys=True),
                last_confirmed_at=last_confirmed_at,
                updated_at=_now(),
            )
            db.add(memory)
            await db.flush()

            message_source_count = 0
            session_source_created = False
            seen_source_keys: set[tuple[str, str | None, str | None]] = set()
            for source_row in source_rows:
                row_source_type = str(source_row.get("source_type") or "session").strip() or "session"
                row_session_id = source_row.get("source_session_id")
                row_message_id = source_row.get("source_message_id")
                if not row_session_id and not row_message_id:
                    continue
                source_key = (
                    "message",
                    row_message_id,
                    None,
                ) if row_message_id is not None else (
                    "session",
                    row_session_id,
                    row_source_type,
                )
                if source_key in seen_source_keys:
                    continue
                seen_source_keys.add(source_key)
                db.add(
                    _build_memory_source(
                        memory_id=memory.id,
                        source_type=row_source_type,
                        source_session_id=row_session_id,
                        source_message_id=row_message_id,
                        snippet=(
                            self._normalize_source_snippet(source_row.get("snippet"))
                            or (summary or normalized_content)[:240]
                        ),
                    )
                )
                if row_message_id is not None:
                    message_source_count += 1
                elif row_session_id is not None:
                    session_source_created = True
            if source_rows:
                await db.flush()

            if superseded_memory is not None:
                try:
                    superseded_metadata_map = json.loads(
                        superseded_memory.metadata_json or "{}"
                    )
                except (TypeError, json.JSONDecodeError):
                    superseded_metadata_map = {}
                if not isinstance(superseded_metadata_map, dict):
                    superseded_metadata_map = {}
                superseded_metadata_map.update(supersedes_metadata or {})
                superseded_metadata_map.setdefault(
                    "superseded_by_memory_id", memory.id
                )
                expected_metadata_guard = (
                    col(Memory.metadata_json).is_(None)
                    if superseded_expected_metadata is None
                    else col(Memory.metadata_json) == superseded_expected_metadata
                )
                superseded_updated = cast(
                    CursorResult[Any],
                    await db.execute(
                        update(Memory)
                        .where(
                            col(Memory.id) == normalized_supersedes_memory_id,
                            col(Memory.status) == superseded_expected_status,
                            col(Memory.updated_at) == superseded_expected_updated_at,
                            expected_metadata_guard,
                            _canonical_memory_without_tombstone_clause(),
                        )
                        .values(
                            status=MemoryStatus.superseded,
                            metadata_json=json.dumps(
                                superseded_metadata_map, sort_keys=True
                            ),
                            updated_at=_now(),
                        )
                    ),
                )
                if superseded_updated.rowcount != 1:
                    raise ValueError(
                        "memory changed before correction; canonical deletion or another memory control won"
                    )

            db.expunge(memory)
            return MemoryWriteResult(
                memory_id=memory.id,
                subject_entity_id=subject_entity_id,
                project_entity_id=project_entity_id,
                message_source_count=message_source_count,
                session_source_created=session_source_created,
            )

    async def add_memory_source(
        self,
        *,
        memory_id: str,
        source_type: str = "session",
        source_session_id: str | None = None,
        source_message_id: str | None = None,
        snippet: str | None = None,
    ) -> MemorySourceWriteResult:
        normalized_source_type = source_type.strip() or "session"
        normalized_snippet = (
            " ".join(snippet.strip().split())[:240]
            if isinstance(snippet, str) and snippet.strip()
            else None
        )
        async with get_session() as db:
            await _begin_canonical_write(db)
            memory = (
                await db.execute(select(Memory).where(Memory.id == memory_id))
            ).scalars().first()
            if memory is None:
                raise ValueError(f"Unknown memory id: {memory_id}")
            tombstone = (
                await db.execute(
                    select(MemoryTombstone).where(
                        MemoryTombstone.memory_id == memory_id
                    )
                )
            ).scalars().first()
            if tombstone is not None or _resolve_canonical_memory_deletion_marker(memory) is not None:
                raise ValueError(
                    "cannot add provenance to canonical memory after operator delete/export redaction"
                )
            stmt = select(MemorySource).where(MemorySource.memory_id == memory_id)
            if source_message_id:
                stmt = stmt.where(MemorySource.source_message_id == source_message_id)
            else:
                stmt = stmt.where(col(MemorySource.source_message_id).is_(None))
                if source_session_id is not None:
                    stmt = stmt.where(MemorySource.source_session_id == source_session_id)
                stmt = stmt.where(MemorySource.source_type == normalized_source_type)
            existing = (await db.execute(stmt)).scalars().first()
            if existing is not None:
                db.expunge(existing)
                return MemorySourceWriteResult(source_id=existing.id, created=False)

            # Touch the canonical row under the tombstone predicate before
            # inserting provenance.  The write lock now serializes this
            # source insertion with delete/export across processes.
            guarded_memory_update = cast(
                CursorResult[Any],
                await db.execute(
                    update(Memory)
                    .where(
                        col(Memory.id) == memory_id,
                        _canonical_memory_without_tombstone_clause(),
                    )
                    .values(updated_at=_now())
                ),
            )
            if guarded_memory_update.rowcount != 1:
                raise ValueError(
                    "cannot add provenance to canonical memory after operator delete/export redaction"
                )

            source = _build_memory_source(
                memory_id=memory_id,
                source_type=normalized_source_type,
                source_session_id=source_session_id,
                source_message_id=source_message_id,
                snippet=normalized_snippet,
            )
            db.add(source)
            await db.flush()
            db.expunge(source)
            return MemorySourceWriteResult(source_id=source.id, created=True)

    async def merge_memory(
        self,
        memory_id: str,
        *,
        summary: str | None = None,
        confidence: float | None = None,
        importance: float | None = None,
        reinforcement_delta: float = 0.25,
        subject_entity_id: str | None = None,
        project_entity_id: str | None = None,
        embedding_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        last_confirmed_at: datetime | None = None,
        message_sources: list[dict[str, str | None]] | None = None,
        session_source: dict[str, str | None] | None = None,
    ) -> MemoryWriteResult:
        def _normalize_timestamp(value: datetime | None) -> datetime | None:
            if value is None:
                return None
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)

        async with get_session() as db:
            await _begin_canonical_write(db)
            memory = (
                await db.execute(select(Memory).where(Memory.id == memory_id))
            ).scalars().first()
            if memory is None:
                raise ValueError(f"Unknown memory id: {memory_id}")
            tombstone = (
                await db.execute(
                    select(MemoryTombstone).where(
                        MemoryTombstone.memory_id == memory_id
                    )
                )
            ).scalars().first()
            if tombstone is not None or _resolve_canonical_memory_deletion_marker(memory) is not None:
                raise ValueError(
                    "cannot merge canonical memory after operator delete/export redaction"
                )

            created_message_source_count = 0
            session_source_created = False
            expected_metadata = memory.metadata_json
            expected_status = _coerce_enum(memory.status, MemoryStatus)
            expected_updated_at = _normalize_timestamp(memory.updated_at)
            expected_metadata_guard = (
                col(Memory.metadata_json).is_(None)
                if expected_metadata is None
                else col(Memory.metadata_json) == expected_metadata
            )
            existing_metadata = json.loads(memory.metadata_json or "{}")
            metadata_changed = False

            if summary and not memory.summary:
                memory.summary = summary
            if confidence is not None:
                memory.confidence = max(memory.confidence, confidence)
            if importance is not None:
                memory.importance = max(memory.importance, importance)
            memory.reinforcement = max(0.0, memory.reinforcement + reinforcement_delta)
            if memory.subject_entity_id is None and subject_entity_id is not None:
                memory.subject_entity_id = subject_entity_id
            if memory.project_entity_id is None and project_entity_id is not None:
                memory.project_entity_id = project_entity_id
            if memory.embedding_id is None and embedding_id:
                memory.embedding_id = embedding_id
            if last_confirmed_at is not None:
                normalized_existing = _normalize_timestamp(memory.last_confirmed_at)
                normalized_candidate = _normalize_timestamp(last_confirmed_at)
                if (
                    normalized_candidate is not None
                    and (
                        normalized_existing is None
                        or normalized_candidate > normalized_existing
                    )
                ):
                    memory.last_confirmed_at = normalized_candidate
                    for key in (
                        "decay_step",
                        "decay_age_days",
                        "archived_reason",
                        "archived_at",
                    ):
                        if key in existing_metadata:
                            existing_metadata.pop(key, None)
                            metadata_changed = True
            if metadata:
                existing_metadata.update(metadata)
                metadata_changed = True
            if metadata_changed:
                memory.metadata_json = json.dumps(existing_metadata, sort_keys=True)
            memory.updated_at = _now()
            updated_at = memory.updated_at
            db.expunge(memory)
            updated_memory = cast(
                CursorResult[Any],
                await db.execute(
                    update(Memory)
                    .where(
                        col(Memory.id) == memory_id,
                        col(Memory.updated_at) == expected_updated_at,
                        col(Memory.status) == expected_status,
                        expected_metadata_guard,
                        _canonical_memory_without_tombstone_clause(),
                    )
                    .values(
                        summary=memory.summary,
                        confidence=memory.confidence,
                        importance=memory.importance,
                        reinforcement=memory.reinforcement,
                        subject_entity_id=memory.subject_entity_id,
                        project_entity_id=memory.project_entity_id,
                        embedding_id=memory.embedding_id,
                        last_confirmed_at=memory.last_confirmed_at,
                        metadata_json=memory.metadata_json,
                        updated_at=updated_at,
                    )
                ),
            )
            if updated_memory.rowcount != 1:
                raise ValueError(
                    "memory changed before merge; canonical deletion or another memory control won"
                )
            for source in message_sources or []:
                source_message_id = source.get("source_message_id")
                if not source_message_id:
                    continue
                existing = (
                    await db.execute(
                        select(MemorySource)
                        .where(MemorySource.memory_id == memory_id)
                        .where(MemorySource.source_message_id == source_message_id)
                    )
                ).scalars().first()
                if existing is not None:
                    continue
                db.add(
                    _build_memory_source(
                        memory_id=memory_id,
                        source_type="message",
                        source_session_id=source.get("source_session_id"),
                        source_message_id=source_message_id,
                        snippet=self._normalize_source_snippet(source.get("snippet")),
                    )
                )
                created_message_source_count += 1

            if session_source:
                source_session_id = session_source.get("source_session_id")
                if source_session_id:
                    existing = (
                        await db.execute(
                            select(MemorySource)
                            .where(MemorySource.memory_id == memory_id)
                            .where(MemorySource.source_type == "session")
                            .where(MemorySource.source_session_id == source_session_id)
                            .where(col(MemorySource.source_message_id).is_(None))
                        )
                    ).scalars().first()
                    if existing is None:
                        db.add(
                            _build_memory_source(
                                memory_id=memory_id,
                                source_type="session",
                                source_session_id=source_session_id,
                                snippet=self._normalize_source_snippet(session_source.get("snippet")),
                            )
                        )
                        session_source_created = True

            await db.flush()
            memory = (
                await db.execute(select(Memory).where(Memory.id == memory_id))
            ).scalars().one()
            db.expunge(memory)
            return MemoryWriteResult(
                memory_id=memory.id,
                subject_entity_id=memory.subject_entity_id,
                project_entity_id=memory.project_entity_id,
                message_source_count=created_message_source_count,
                session_source_created=session_source_created,
            )

    async def _cas_update_scoped_memory(
        self,
        db,
        memory: Memory,
        *,
        values_builder,
    ) -> Memory | None:
        """Update an existing scoped row only when its control snapshot holds."""

        def _normalize_timestamp(value: datetime) -> datetime:
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)

        async def _select_memory_by_id(memory_id: str) -> Memory | None:
            return (
                await db.execute(select(Memory).where(Memory.id == memory_id))
            ).scalars().first()

        for _attempt in range(2):
            if _resolve_canonical_memory_deletion_marker(memory) is not None:
                return None
            expected_metadata = memory.metadata_json
            expected_status = _coerce_enum(memory.status, MemoryStatus)
            expected_updated_at = _normalize_timestamp(memory.updated_at)
            expected_metadata_guard = (
                col(Memory.metadata_json).is_(None)
                if expected_metadata is None
                else col(Memory.metadata_json) == expected_metadata
            )
            result = cast(
                CursorResult[Any],
                await db.execute(
                    update(Memory)
                    .where(
                        col(Memory.id) == memory.id,
                        col(Memory.updated_at) == expected_updated_at,
                        col(Memory.status) == expected_status,
                        expected_metadata_guard,
                        _canonical_memory_without_tombstone_clause(),
                    )
                    .values(**values_builder(memory))
                ),
            )
            if result.rowcount == 1:
                return memory

            # A competing control may have committed after the read. Reset
            # this transaction before reconciling the current row so a winning
            # canonical delete can never be overwritten.
            await db.rollback()
            await _begin_canonical_write(db)
            refreshed_memory = await _select_memory_by_id(memory.id)
            if refreshed_memory is None:
                return None
            memory = refreshed_memory
        return None

    async def sync_scoped_memory(
        self,
        *,
        kind: MemoryKind | str,
        scope: dict[str, Any],
        content: str | None,
        summary: str | None = None,
        category: MemoryCategory | str | None = None,
        confidence: float = 0.7,
        importance: float = 0.7,
        reinforcement: float = 1.0,
        metadata: dict[str, Any] | None = None,
        source_session_id: str | None = None,
        last_confirmed_at: datetime | None = None,
    ) -> MemoryWriteResult | None:
        """Create or refresh one memory for a stable kind/scope pair.

        ``None`` means either the existing empty-content archive path ran, a
        non-empty ingress was suppressed because the existing row carries a
        canonical delete/export tombstone, or a concurrent row change could
        not be reconciled safely. These outcomes are no-ops and are not
        successful write receipts.
        """

        normalized_kind = _coerce_enum(kind, MemoryKind)
        normalized_category = _coerce_enum(
            category if category is not None else MemoryCategory.preference,
            MemoryCategory,
        )
        normalized_scope = {
            str(key): value
            for key, value in (scope or {}).items()
            if str(key).strip() and value is not None
        }
        if not normalized_scope:
            raise ValueError("scope must contain at least one key")

        normalized_content = content.strip() if isinstance(content, str) else ""
        normalized_summary = (
            summary.strip() if isinstance(summary, str) and summary.strip() else None
        )
        merged_metadata = dict(normalized_scope)
        if isinstance(metadata, dict):
            merged_metadata.update(metadata)
        normalized_scope_key = self._scoped_memory_key(
            kind=normalized_kind,
            scope=normalized_scope,
        )

        def _normalize_timestamp(value: datetime | None) -> datetime | None:
            if value is None:
                return None
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)

        def _matches_scope(memory: Memory) -> bool:
            try:
                payload = json.loads(memory.metadata_json or "{}")
            except json.JSONDecodeError:
                return False
            if not isinstance(payload, dict):
                return False
            return all(payload.get(key) == value for key, value in normalized_scope.items())

        lock = self._get_scoped_memory_lock(
            kind=normalized_kind,
            scope=normalized_scope,
        )
        async with lock:
            async with get_session() as db:
                await _begin_canonical_write(db)
                memory = (
                    await db.execute(
                        select(Memory)
                        .where(Memory.kind == normalized_kind)
                        .where(Memory.scope_key == normalized_scope_key)
                        .order_by(col(Memory.updated_at).desc(), col(Memory.created_at).desc())
                    )
                ).scalars().first()
                if memory is None:
                    candidates = (
                        await db.execute(
                            select(Memory)
                            .where(Memory.kind == normalized_kind)
                            .order_by(col(Memory.updated_at).desc(), col(Memory.created_at).desc())
                        )
                    ).scalars().all()
                    memory = next((item for item in candidates if _matches_scope(item)), None)

                if memory is not None:
                    if not normalized_content and _resolve_canonical_memory_deletion_marker(memory) is not None:
                        return None
                    tombstone = (
                        await db.execute(select(MemoryTombstone).where(MemoryTombstone.memory_id == memory.id))
                    ).scalars().first()
                    if tombstone is not None:
                        return None
                    if _resolve_canonical_memory_deletion_marker(memory) is not None:
                        return None

                if not normalized_content:
                    if memory is None:
                        return None
                    await self._cas_update_scoped_memory(
                        db,
                        memory,
                        values_builder=lambda _current: {
                            "status": MemoryStatus.archived,
                            "updated_at": _now(),
                            "scope_key": normalized_scope_key,
                            "metadata_json": json.dumps(merged_metadata, sort_keys=True),
                        },
                    )
                    return None

                if memory is None:
                    try:
                        unresolved_tombstone = (
                            await db.execute(
                                select(MemoryTombstone.id)
                                .outerjoin(Memory, col(Memory.id) == col(MemoryTombstone.memory_id))
                                .where(col(Memory.id).is_(None))
                                .limit(1)
                            )
                        ).scalars().first()
                    except SQLAlchemyError:
                        # A missing or unavailable deletion authority must not
                        # permit a new learning/provider row to be created.
                        return None
                    if unresolved_tombstone is not None:
                        return None
                    memory = Memory(
                        content=normalized_content,
                        category=normalized_category,
                        kind=normalized_kind,
                        source_session_id=source_session_id,
                        summary=normalized_summary,
                        confidence=confidence,
                        importance=importance,
                        reinforcement=reinforcement,
                        scope_key=normalized_scope_key,
                        metadata_json=json.dumps(merged_metadata, sort_keys=True),
                        status=MemoryStatus.active,
                        last_confirmed_at=_normalize_timestamp(last_confirmed_at),
                    )
                    db.add(memory)
                    try:
                        await db.flush()
                    except IntegrityError:
                        await db.rollback()
                        await _begin_canonical_write(db)
                        memory = (
                            await db.execute(
                                select(Memory)
                                .where(Memory.kind == normalized_kind)
                                .where(Memory.scope_key == normalized_scope_key)
                            )
                        ).scalars().first()
                        if memory is None:
                            raise
                        memory = await self._cas_update_scoped_memory(
                            db,
                            memory,
                            values_builder=lambda current: {
                                "content": normalized_content,
                                "category": normalized_category,
                                "summary": normalized_summary,
                                "confidence": confidence,
                                "importance": importance,
                                "reinforcement": max(current.reinforcement, reinforcement),
                                "status": MemoryStatus.active,
                                "scope_key": normalized_scope_key,
                                "metadata_json": json.dumps(merged_metadata, sort_keys=True),
                                "updated_at": _now(),
                                **(
                                    {"source_session_id": source_session_id}
                                    if source_session_id
                                    else {}
                                ),
                                **(
                                    {
                                        "last_confirmed_at": _normalize_timestamp(last_confirmed_at)
                                    }
                                    if last_confirmed_at is not None
                                    else {}
                                ),
                            },
                        )
                        if memory is None:
                            return None
                    db.expunge(memory)
                    return MemoryWriteResult(memory_id=memory.id)

                memory = await self._cas_update_scoped_memory(
                    db,
                    memory,
                    values_builder=lambda current: {
                        "content": normalized_content,
                        "category": normalized_category,
                        "summary": normalized_summary,
                        "confidence": confidence,
                        "importance": importance,
                        "reinforcement": max(current.reinforcement, reinforcement),
                        "status": MemoryStatus.active,
                        "scope_key": normalized_scope_key,
                        "metadata_json": json.dumps(merged_metadata, sort_keys=True),
                        "updated_at": _now(),
                        **(
                            {"source_session_id": source_session_id}
                            if source_session_id
                            else {}
                        ),
                        **(
                            {"last_confirmed_at": _normalize_timestamp(last_confirmed_at)}
                            if last_confirmed_at is not None
                            else {}
                        ),
                    },
                )
                if memory is None:
                    return None
                db.expunge(memory)
                return MemoryWriteResult(
                    memory_id=memory.id,
                    subject_entity_id=memory.subject_entity_id,
                    project_entity_id=memory.project_entity_id,
                )

    async def create_episode(
        self,
        *,
        episode_type: MemoryEpisodeType | str = MemoryEpisodeType.conversation,
        summary: str,
        content: str,
        session_id: str | None = None,
        source_message_id: str | None = None,
        source_tool_name: str | None = None,
        source_role: str | None = None,
        subject_entity_id: str | None = None,
        project_entity_id: str | None = None,
        salience: float = 0.5,
        confidence: float = 0.5,
        metadata: dict[str, Any] | None = None,
        observed_at: datetime | None = None,
    ) -> MemoryEpisode:
        episodes = await self.create_episode_batch(
            items=[
                {
                    "episode_type": episode_type,
                    "summary": summary,
                    "content": content,
                    "session_id": session_id,
                    "source_message_id": source_message_id,
                    "source_tool_name": source_tool_name,
                    "source_role": source_role,
                    "subject_entity_id": subject_entity_id,
                    "project_entity_id": project_entity_id,
                    "salience": salience,
                    "confidence": confidence,
                    "metadata": metadata,
                    "observed_at": observed_at,
                }
            ]
        )
        return episodes[0]

    async def create_episode_batch(
        self,
        *,
        items: list[dict[str, Any]],
    ) -> list[MemoryEpisode]:
        if not items:
            return []
        normalized_items = [
            self._normalize_episode_kwargs(
                episode_type=item.get("episode_type", MemoryEpisodeType.conversation),
                summary=str(item.get("summary", "")),
                content=str(item.get("content", "")),
                session_id=item.get("session_id"),
                source_message_id=item.get("source_message_id"),
                source_tool_name=item.get("source_tool_name"),
                source_role=item.get("source_role"),
                subject_entity_id=item.get("subject_entity_id"),
                project_entity_id=item.get("project_entity_id"),
                salience=float(item.get("salience", 0.5)),
                confidence=float(item.get("confidence", 0.5)),
                metadata=item.get("metadata") if isinstance(item.get("metadata"), dict) else None,
                observed_at=item.get("observed_at"),
            )
            for item in items
        ]

        async with get_session() as db:
            episodes: list[MemoryEpisode] = []
            for episode_kwargs in normalized_items:
                episode = MemoryEpisode(**episode_kwargs)
                db.add(episode)
                episodes.append(episode)
            await db.flush()
            for episode in episodes:
                db.expunge(episode)
            return episodes

    async def mark_memory_tombstoned(
        self,
        memory_id: str,
        *,
        actor: str,
        reason: str | None = None,
        metadata_updates: dict[str, Any] | None = None,
        deleted_at: datetime | None = None,
    ) -> MemoryTombstoneWriteResult:
        """Serialize repeated local delete requests for one canonical row."""

        normalized_memory_id = str(memory_id or "").strip()
        lock = self._get_scoped_memory_lock(
            kind=MemoryKind.fact,
            scope={"purpose": "canonical_tombstone", "memory_id": normalized_memory_id},
        )
        async with lock:
            async with self._canonical_memory_lock:
                return await self._mark_memory_tombstoned(
                    memory_id,
                    actor=actor,
                    reason=reason,
                    metadata_updates=metadata_updates,
                    deleted_at=deleted_at,
                )

    async def _mark_memory_tombstoned(
        self,
        memory_id: str,
        *,
        actor: str,
        reason: str | None = None,
        metadata_updates: dict[str, Any] | None = None,
        deleted_at: datetime | None = None,
    ) -> MemoryTombstoneWriteResult:
        """Atomically redact a canonical row and record its delete authority.

        Repeating the operation is idempotent: the first actor/reason/time in
        the ledger remain authoritative while the canonical redaction is
        re-applied.  The ledger has no content field so a restore cannot use
        it to recover deleted material.
        """

        normalized_memory_id = str(memory_id or "").strip()
        normalized_actor = str(actor or "").strip()
        normalized_reason = str(reason or _CANONICAL_MEMORY_DELETE_EXPORT_REASON).strip()
        if not normalized_memory_id:
            raise ValueError("memory_id must be non-empty")
        if not normalized_actor:
            raise ValueError("actor must be non-empty")
        if not normalized_reason:
            normalized_reason = _CANONICAL_MEMORY_DELETE_EXPORT_REASON
        if len(normalized_actor) > 255 or len(normalized_reason) > 255:
            raise ValueError("actor and reason must be at most 255 characters")
        deletion_time = deleted_at or _now()
        if deletion_time.tzinfo is None:
            deletion_time = deletion_time.replace(tzinfo=timezone.utc)
        else:
            deletion_time = deletion_time.astimezone(timezone.utc)

        async with get_session() as db:
            await _begin_canonical_write(db)
            result = await self.mark_memory_tombstoned_in_session(db, memory_id, actor=actor,
                reason=reason, metadata_updates=metadata_updates, deleted_at=deleted_at)
        from src.memory.snapshots import invalidate_bounded_guardian_snapshot_cache

        invalidate_bounded_guardian_snapshot_cache()
        return result

    async def mark_memory_tombstoned_in_session(self, db, memory_id, *, actor, reason=None,
                                              metadata_updates=None, deleted_at=None):
        """Use the canonical tombstone owner inside an existing immediate writer."""
        normalized_memory_id = str(memory_id or "").strip()
        normalized_actor = str(actor or "").strip()
        normalized_reason = str(reason or _CANONICAL_MEMORY_DELETE_EXPORT_REASON).strip()
        if not normalized_memory_id:
            raise ValueError("memory_id must be non-empty")
        if not normalized_actor:
            raise ValueError("actor must be non-empty")
        if not normalized_reason:
            normalized_reason = _CANONICAL_MEMORY_DELETE_EXPORT_REASON
        if len(normalized_actor) > 255 or len(normalized_reason) > 255:
            raise ValueError("actor and reason must be at most 255 characters")
        deletion_time = deleted_at or _now()
        if deletion_time.tzinfo is None:
            deletion_time = deletion_time.replace(tzinfo=timezone.utc)
        else:
            deletion_time = deletion_time.astimezone(timezone.utc)

        memory = (
            await db.execute(select(Memory).where(Memory.id == normalized_memory_id))
        ).scalars().first()
        if memory is None:
            raise ValueError(f"Unknown memory id: {normalized_memory_id}")

        tombstone = (
            await db.execute(
                select(MemoryTombstone).where(
                    MemoryTombstone.memory_id == normalized_memory_id
                )
            )
        ).scalars().first()
        created = tombstone is None
        if tombstone is None:
            tombstone = MemoryTombstone(
                memory_id=normalized_memory_id,
                actor=normalized_actor,
                reason=normalized_reason,
                created_at=deletion_time,
            )
            db.add(tombstone)
            await db.flush()
        # Once the ledger row exists its actor, reason, and timestamp are
        # immutable audit authority.  A repeated request may reapply
        # redaction, but must not replace first-request provenance with a
        # later caller's metadata.
        updates = dict(metadata_updates or {}) if created else {}
        try:
            metadata = json.loads(memory.metadata_json or "{}")
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        metadata.update(updates)
        metadata["canonical_tombstone_id"] = tombstone.id
        metadata["archived_reason"] = _CANONICAL_MEMORY_DELETE_EXPORT_REASON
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
            .where(MemorySource.memory_id == normalized_memory_id)
            .where(MemorySource.snippet.is_not(None))
            .values(snippet=None)
        )
        # M5 proposal previews and decision receipts are a privacy
        # projection of canonical memory.  The tombstone wins in the
        # same immediate transaction and invalidates any pending/confirmed
        # dispatch effect before commit.
        from src.memory.m5 import redact_m5_memory_references

        await redact_m5_memory_references(db, normalized_memory_id)
        await db.execute(
            update(MemorySnapshot)
            .values(content="", source_hash=None, updated_at=tombstone.created_at)
        )
        await db.flush()
        db.expunge(memory)
        db.expunge(tombstone)
        from src.memory.snapshots import invalidate_bounded_guardian_snapshot_cache

        invalidate_bounded_guardian_snapshot_cache()
        return MemoryTombstoneWriteResult(
            memory=memory,
            tombstone=tombstone,
            created=created,
        )

    async def reconcile_memory_tombstones(
        self,
        *,
        owner_session_id: str | None = None,
        _acquire_lock: bool = True,
    ) -> dict[str, int | str]:
        """Re-apply durable canonical deletion authority after a stale restore.

        The result is a deterministic operator receipt.  ``degraded`` means a
        ledger row refers to a missing memory row and therefore requires
        operator restore repair; no deleted content is returned.  Recovery
        callers pass their authenticated owner so receipt counts and revision
        inputs cannot disclose another owner's tombstone activity.

        Reads check for due work in a deferred snapshot first and take the
        canonical lock plus SQLite's writer lock only when a tombstone must
        actually be re-applied (#1074). Callers that already hold the lock
        (``_acquire_lock=False``) always run the serialized pass.
        """

        normalized_owner = str(owner_session_id or "").strip()
        if not _acquire_lock:
            return await self._reconcile_memory_tombstones_pass(normalized_owner, apply=True)
        owned_scope = _TOMBSTONE_RECONCILIATION_SCOPE.get()
        scope = owned_scope[1] if owned_scope is not None and owned_scope[0] is asyncio.current_task() else None
        if scope is not None and normalized_owner in scope:
            return dict(scope[normalized_owner])
        receipt = await self._reconcile_memory_tombstones_pass(normalized_owner, apply=False)
        if receipt.pop("reapply_due"):
            async with self._canonical_memory_lock:
                receipt = await self._reconcile_memory_tombstones_pass(normalized_owner, apply=True)
            if receipt.get("reapplied_count"):
                # Work was actually due (#1074): purge the reapplied rows'
                # vectors and report that owner's status, then finish any
                # other pending purge (a failed purge, a crash after commit,
                # a task-method delete) without widening the receipt.  A
                # reconcile with nothing reapplied never purges, so ordinary
                # recall does no store work.  Backend startup and each NEAR
                # re-index also finish pending purges.
                purge = await self.purge_pending_derived_vectors(owner_session_id=normalized_owner or None)
                receipt[DERIVED_VECTOR_PURGE_KEY] = purge[DERIVED_VECTOR_PURGE_KEY]
                if normalized_owner:
                    await self.purge_pending_derived_vectors()
        if scope is not None:
            scope[normalized_owner] = dict(receipt)
        return receipt

    async def _reconcile_memory_tombstones_pass(
        self,
        normalized_owner: str,
        *,
        apply: bool,
    ) -> dict[str, int | str]:
        checked_count = 0
        reapplied_count = 0
        missing_memory_count = 0
        reapply_due = 0
        async with get_session() as db:
            if apply:
                await _begin_canonical_write(db)
            else:
                # One consistent WAL snapshot without the writer lock.
                await db.execute(text("BEGIN"))
            tombstone_statement = select(MemoryTombstone)
            if normalized_owner:
                tombstone_statement = tombstone_statement.join(
                    Memory,
                    col(Memory.id) == col(MemoryTombstone.memory_id),
                ).where(Memory.source_session_id == normalized_owner)
            tombstones = (
                await db.execute(
                    tombstone_statement.order_by(
                        col(MemoryTombstone.created_at).asc(),
                        col(MemoryTombstone.id).asc(),
                    )
                )
            ).scalars().all()
            for tombstone in tombstones:
                checked_count += 1
                memory_statement = select(Memory).where(Memory.id == tombstone.memory_id)
                if normalized_owner:
                    memory_statement = memory_statement.where(Memory.source_session_id == normalized_owner)
                memory = (await db.execute(memory_statement)).scalars().first()
                if memory is None:
                    missing_memory_count += 1
                    continue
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
                        "last_action_at": tombstone.created_at.isoformat(),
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
                    "recorded_at": tombstone.created_at.isoformat(),
                }
                needs_reapply = any(
                    (
                        memory.status != MemoryStatus.archived,
                        memory.content != _CANONICAL_MEMORY_DELETE_CONTENT,
                        memory.summary != _CANONICAL_MEMORY_DELETE_CONTENT,
                        float(memory.confidence or 0.0) != 0.0,
                        float(memory.importance or 0.0) != 0.0,
                        float(memory.reinforcement or 0.0) != 0.0,
                        memory.metadata_json != json.dumps(metadata, sort_keys=True),
                    )
                )
                unredacted_source = (
                    col(MemorySource.memory_id) == tombstone.memory_id,
                    col(MemorySource.snippet).is_not(None),
                )
                if not apply:
                    if needs_reapply or (
                        await db.execute(select(MemorySource.id).where(*unredacted_source).limit(1))
                    ).first() is not None:
                        reapply_due += 1
                    continue
                source_redaction = cast(
                    CursorResult[Any],
                    await db.execute(
                        update(MemorySource)
                        .where(*unredacted_source)
                        .values(snippet=None)
                    ),
                )
                if needs_reapply or source_redaction.rowcount > 0:
                    # The restored row may have been re-embedded; its
                    # derived vector must go too (#1119).
                    mark_derived_vector_purge_pending(metadata)
                    memory.status = MemoryStatus.archived
                    memory.content = _CANONICAL_MEMORY_DELETE_CONTENT
                    memory.summary = _CANONICAL_MEMORY_DELETE_CONTENT
                    memory.confidence = 0.0
                    memory.importance = 0.0
                    memory.reinforcement = 0.0
                    memory.metadata_json = json.dumps(metadata, sort_keys=True)
                    memory.updated_at = _now()
                    db.add(memory)
                    reapplied_count += 1
            if reapplied_count > 0:
                await db.execute(
                    update(MemorySnapshot)
                    .values(content="", source_hash=None, updated_at=_now())
                )
            await db.flush()
        receipt: dict[str, int | str] = {
            "schema_version": "guardian.memory_tombstone.v1",
            "status": "degraded" if missing_memory_count else "ready",
            "checked_count": checked_count,
            "reapplied_count": reapplied_count,
            "missing_memory_count": missing_memory_count,
        }
        if not apply:
            receipt["reapply_due"] = reapply_due
        return receipt

    async def update_memory_control_metadata(
        self,
        memory_id: str,
        *,
        status: MemoryStatus | str | None = None,
        content: str | None = None,
        summary: str | None = None,
        confidence: float | None = None,
        importance: float | None = None,
        reinforcement: float | None = None,
        metadata_updates: dict[str, Any] | None = None,
        last_confirmed_at: datetime | None = None,
    ) -> Memory:
        normalized_memory_id = str(memory_id or "").strip()
        if not normalized_memory_id:
            raise ValueError("memory_id must be non-empty")

        def _normalize_timestamp(value: datetime | None) -> datetime | None:
            if value is None:
                return None
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)

        async with get_session() as db:
            await _begin_canonical_write(db)
            memory = (
                await db.execute(select(Memory).where(Memory.id == normalized_memory_id))
            ).scalars().first()
            if memory is None:
                raise ValueError(f"Unknown memory id: {normalized_memory_id}")

            requested_status = (
                _coerce_enum(status, MemoryStatus)
                if status is not None
                else None
            )
            tombstone = (
                await db.execute(
                    select(MemoryTombstone).where(
                        MemoryTombstone.memory_id == normalized_memory_id
                    )
                )
            ).scalars().first()
            if tombstone is not None or _resolve_canonical_memory_deletion_marker(memory) is not None:
                if requested_status is MemoryStatus.active:
                    raise ValueError(
                        "cannot reactivate canonical memory after operator delete/export redaction"
                    )
                raise ValueError(
                    "cannot mutate canonical memory after operator delete/export redaction"
                )

            expected_status = _coerce_enum(memory.status, MemoryStatus)
            expected_metadata = memory.metadata_json
            expected_updated_at = _normalize_timestamp(memory.updated_at)
            expected_metadata_guard = (
                col(Memory.metadata_json).is_(None)
                if expected_metadata is None
                else col(Memory.metadata_json) == expected_metadata
            )
            expected_updated_at_guard = (
                col(Memory.updated_at).is_(None)
                if expected_updated_at is None
                else col(Memory.updated_at) == expected_updated_at
            )

            if requested_status is not None:
                memory.status = requested_status
            if isinstance(content, str):
                normalized_content = content.strip()
                if not normalized_content:
                    raise ValueError("content must be non-empty")
                memory.content = normalized_content
            if isinstance(summary, str):
                memory.summary = summary.strip() or None
            if confidence is not None:
                memory.confidence = max(0.0, min(1.0, float(confidence)))
            if importance is not None:
                memory.importance = max(0.0, min(1.0, float(importance)))
            if reinforcement is not None:
                memory.reinforcement = max(0.0, float(reinforcement))
            if last_confirmed_at is not None:
                memory.last_confirmed_at = _normalize_timestamp(last_confirmed_at)

            metadata: dict[str, Any]
            try:
                parsed_metadata = json.loads(memory.metadata_json or "{}")
            except json.JSONDecodeError:
                parsed_metadata = {}
            metadata = parsed_metadata if isinstance(parsed_metadata, dict) else {}
            if metadata_updates:
                metadata.update(metadata_updates)
                memory.metadata_json = json.dumps(metadata, sort_keys=True)

            memory.updated_at = _now()
            db.expunge(memory)
            guarded_update = cast(
                CursorResult[Any],
                await db.execute(
                    update(Memory)
                    .where(
                        col(Memory.id) == normalized_memory_id,
                        col(Memory.status) == expected_status,
                        expected_metadata_guard,
                        expected_updated_at_guard,
                        _canonical_memory_without_tombstone_clause(),
                    )
                    .values(
                        status=requested_status or expected_status,
                        content=memory.content,
                        summary=memory.summary,
                        confidence=memory.confidence,
                        importance=memory.importance,
                        reinforcement=memory.reinforcement,
                        last_confirmed_at=memory.last_confirmed_at,
                        metadata_json=memory.metadata_json,
                        updated_at=memory.updated_at,
                    )
                ),
            )
            if guarded_update.rowcount != 1:
                raise ValueError(
                    "memory changed before control update; canonical deletion or another memory control won"
                )
            memory = (
                await db.execute(
                    select(Memory).where(Memory.id == normalized_memory_id)
                )
            ).scalars().one()
            db.expunge(memory)
            return memory

    async def rollback_memory_if_unchanged(
        self,
        memory_id: str,
        *,
        expected_updated_at: datetime,
        expected_metadata_json: str | None,
        expected_status: MemoryStatus | str,
        confidence: float,
        importance: float,
        reinforcement: float,
        last_confirmed_at: datetime,
        metadata_updates: dict[str, Any],
    ) -> Memory:
        """Restore one memory only when its control snapshot is unchanged.

        The conditional update closes the read-then-write race with
        delete/export: if another control commits after the caller reads the
        memory, the expected timestamp or metadata no longer matches and this
        method performs no activation.
        """

        normalized_memory_id = str(memory_id or "").strip()
        if not normalized_memory_id:
            raise ValueError("memory_id must be non-empty")
        normalized_status = _coerce_enum(expected_status, MemoryStatus)
        expected_metadata = expected_metadata_json
        try:
            parsed_metadata = json.loads(expected_metadata or "{}")
        except json.JSONDecodeError:
            parsed_metadata = {}
        metadata = parsed_metadata if isinstance(parsed_metadata, dict) else {}
        metadata.update(metadata_updates or {})

        def _normalize_timestamp(value: datetime) -> datetime:
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)

        expected_metadata_guard = (
            col(Memory.metadata_json).is_(None)
            if expected_metadata is None
            else col(Memory.metadata_json) == expected_metadata
        )
        async with get_session() as db:
            await _begin_canonical_write(db)
            existing = (
                await db.execute(select(Memory).where(Memory.id == normalized_memory_id))
            ).scalars().first()
            if existing is not None and _resolve_canonical_memory_deletion_marker(existing) is not None:
                raise ValueError(
                    "cannot rollback canonical memory after operator delete/export redaction"
                )
            result = cast(
                CursorResult[Any],
                await db.execute(
                    update(Memory)
                    .where(
                        col(Memory.id) == normalized_memory_id,
                        col(Memory.updated_at) == _normalize_timestamp(expected_updated_at),
                        col(Memory.status) == normalized_status,
                        expected_metadata_guard,
                        _canonical_memory_without_tombstone_clause(),
                    )
                    .values(
                        status=MemoryStatus.active,
                        confidence=max(0.0, min(1.0, float(confidence))),
                        importance=max(0.0, min(1.0, float(importance))),
                        reinforcement=max(0.0, float(reinforcement)),
                        last_confirmed_at=_normalize_timestamp(last_confirmed_at),
                        metadata_json=json.dumps(metadata, sort_keys=True),
                        updated_at=_now(),
                    )
                ),
            )
            if result.rowcount != 1:
                raise ValueError(
                    "memory changed before rollback; canonical deletion or another "
                    "memory control won"
                )
            memory = (
                await db.execute(select(Memory).where(Memory.id == normalized_memory_id))
            ).scalars().first()
            if memory is None:  # pragma: no cover - guarded update matched a row
                raise ValueError(f"Unknown memory id: {normalized_memory_id}")
            db.expunge(memory)
            return memory

    async def update_memory_control(
        self,
        memory_id: str,
        *,
        status: MemoryStatus | str | None = None,
        content: str | None = None,
        summary: str | None = None,
        confidence: float | None = None,
        importance: float | None = None,
        reinforcement: float | None = None,
        metadata: dict[str, Any] | None = None,
        last_confirmed_at: datetime | None = None,
    ) -> Memory:
        return await self.update_memory_control_metadata(
            memory_id,
            status=status,
            content=content,
            summary=summary,
            confidence=confidence,
            importance=importance,
            reinforcement=reinforcement,
            metadata_updates=metadata,
            last_confirmed_at=last_confirmed_at,
        )

    async def create_edge(
        self,
        *,
        from_memory_id: str,
        to_memory_id: str,
        edge_type: MemoryEdgeType | str = MemoryEdgeType.related,
        weight: float = 1.0,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryEdge:
        normalized_from_memory_id = str(from_memory_id or "").strip()
        normalized_to_memory_id = str(to_memory_id or "").strip()
        if not normalized_from_memory_id or not normalized_to_memory_id:
            raise ValueError("from_memory_id and to_memory_id must be non-empty")
        normalized_edge_type = _coerce_enum(edge_type, MemoryEdgeType)
        endpoint_ids = {normalized_from_memory_id, normalized_to_memory_id}
        async with self._canonical_memory_lock:
            async with get_session() as db:
                # Edge creation is a canonical write.  Serialize the endpoint
                # check with tombstone writes so a deleted endpoint cannot be
                # admitted between the check and the insert.
                await _begin_canonical_write(db)
                endpoint_result = await db.execute(
                    select(Memory).where(
                        col(Memory.id).in_(endpoint_ids),
                        _canonical_memory_without_tombstone_clause(),
                    )
                )
                canonical_endpoint_ids = {
                    memory.id
                    for memory in endpoint_result.scalars().all()
                    if _resolve_canonical_memory_deletion_marker(memory) is None
                }
                if canonical_endpoint_ids != endpoint_ids:
                    raise ValueError(
                        "edge endpoints must reference existing canonical memories"
                    )

                existing = (
                    await db.execute(
                        select(MemoryEdge)
                        .where(MemoryEdge.from_memory_id == normalized_from_memory_id)
                        .where(MemoryEdge.to_memory_id == normalized_to_memory_id)
                        .where(MemoryEdge.edge_type == normalized_edge_type)
                    )
                ).scalars().first()
                if existing is not None:
                    db.expunge(existing)
                    return existing
                edge = MemoryEdge(
                    from_memory_id=normalized_from_memory_id,
                    to_memory_id=normalized_to_memory_id,
                    edge_type=normalized_edge_type,
                    weight=weight,
                    metadata_json=json.dumps(metadata or {}, sort_keys=True),
                )
                db.add(edge)
                await db.flush()
                db.expunge(edge)
                return edge

    async def save_snapshot(
        self,
        *,
        kind: MemorySnapshotKind | str = MemorySnapshotKind.bounded_guardian_context,
        content: str,
        source_hash: str | None = None,
        canonical_tombstone_revision: str | None = None,
        lock_wait_ms: int | None = None,
    ) -> MemorySnapshot:
        normalized_kind = _coerce_enum(kind, MemorySnapshotKind)
        reconciliation = await self.reconcile_memory_tombstones()
        if reconciliation.get("status") != "ready":
            raise RuntimeError("canonical memory authority unavailable for snapshot write")
        async with get_session() as db:
            if lock_wait_ms is not None:
                # Cache writers on read paths give up instead of queueing.
                await bound_lock_wait(db, lock_wait_ms)
            await _begin_canonical_write(db)
            current_revision = await _memory_tombstone_revision(db)
            if canonical_tombstone_revision is None:
                if current_revision != _EMPTY_TOMBSTONE_REVISION:
                    raise RuntimeError(
                        "snapshot write requires a canonical tombstone revision"
                    )
            elif canonical_tombstone_revision != current_revision:
                raise RuntimeError(
                    "canonical memory changed before snapshot write"
                )
            result = await db.execute(
                select(MemorySnapshot).where(MemorySnapshot.kind == normalized_kind)
            )
            snapshot = result.scalars().first()
            if snapshot is None:
                snapshot = MemorySnapshot(
                    kind=normalized_kind,
                    content=content,
                    source_hash=source_hash,
                    canonical_tombstone_revision=current_revision,
                )
            else:
                snapshot.content = content
                snapshot.source_hash = source_hash
                snapshot.canonical_tombstone_revision = current_revision
                snapshot.updated_at = _now()
            db.add(snapshot)
            try:
                await db.flush()
            except IntegrityError:
                await db.rollback()
                await _begin_canonical_write(db)
                snapshot = (
                    await db.execute(
                        select(MemorySnapshot).where(MemorySnapshot.kind == normalized_kind)
                    )
                ).scalars().one()
                snapshot.content = content
                snapshot.source_hash = source_hash
                snapshot.canonical_tombstone_revision = current_revision
                snapshot.updated_at = _now()
                db.add(snapshot)
                await db.flush()
            db.expunge(snapshot)
            return snapshot


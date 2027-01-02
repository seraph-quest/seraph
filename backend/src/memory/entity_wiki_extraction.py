"""Consented, zero-LLM daily proposal-only Entity Wiki extraction (#1313).

Scans newly added owner-scoped ``Memory`` and ``ConnectorEvidence`` records
since each owner's durable composite watermark ``(created_at, id)`` and stages
deterministic, verbatim-cited ``PENDING_REVIEW`` (``status="proposed"``) fact
proposals via ``propose_fact_in_session``.

Security and architecture invariants:
- Per-owner opt-in consent defaults strictly to ``False``. When disabled, runs
  are a complete no-op with zero proposals and zero watermark advancement.
- Zero LLM / provider / broker calls (``allow_model_inference=False``).
- Never auto-accepts facts and never mutates accepted wiki or ``MemoryFact`` rows.
- Strict owner isolation: every source row, target entity, and watermark belongs
  to exactly one ``OperatorIdentity``.
- Bounded per-owner scan limits; clock reads exclusively via ``get_clock()``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import logging
from typing import Any

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from src.audit.runtime import log_scheduler_job_event
from src.db.engine import get_session
from src.db.fact_models import EntityWikiExtractionState
from src.db.models import (
    ConnectorEvidence,
    Memory,
    MemoryStatus,
    MemoryTombstone,
    OperatorIdentity,
    OperatorSession,
)
from src.memory.facts import (
    _FORGOTTEN_MEMORY_SENTINEL,
    _SQLITE_IN_CHUNK,
    FactReviewError,
    _audit,
    _chunked,
    _decrypt_connector_evidence_in_session,
    _entity_for_owner,
    _is_entity_anchored_for_owner,
    _owner,
    _writer,
    extract_facts_from_connector_evidence,
    extract_facts_from_memory_records,
    propose_fact_in_session,
)
from src.runtime_plugins.lifecycle import (
    LifecycleBlocked,
    assert_tick_fence,
    current_tick,
    fenced_step,
)
from src.utils.clock import get_clock

logger = logging.getLogger(__name__)

ENTITY_WIKI_DAILY_EXTRACT_JOB_ID = "entity_wiki_daily_extract_proposals"

MAX_DAILY_SCAN_MEMORIES = 50
MAX_DAILY_SCAN_CONNECTOR_ITEMS = 50
MAX_DAILY_PROPOSALS_PER_OWNER = 25
_MAX_CANDIDATES_PER_RECORD = 8


class ExtractionRunStatus(StrEnum):
    """Structured outcome status for one owner's daily extraction pass."""

    CONSENT_DISABLED = "consent_disabled"
    NO_ANCHORED_ENTITY = "no_anchored_entity"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"


@dataclass(frozen=True)
class OwnerExtractionConsent:
    """Typed owner-scoped consent and watermark projection."""

    owner_identity_id: str
    enabled: bool
    default_entity_id: str | None
    include_memory: bool
    include_connector_items: bool
    memory_watermark_at: str | None
    memory_watermark_id: str | None
    connector_watermark_at: str | None
    connector_watermark_id: str | None
    last_run_at: str | None
    last_run_status: str | None
    last_proposed_count: int
    last_skipped_count: int
    consented_at: str | None
    revoked_at: str | None
    revision: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "default_entity_id": self.default_entity_id,
            "include_memory": self.include_memory,
            "include_connector_items": self.include_connector_items,
            "memory_watermark_at": self.memory_watermark_at,
            "memory_watermark_id": self.memory_watermark_id,
            "connector_watermark_at": self.connector_watermark_at,
            "connector_watermark_id": self.connector_watermark_id,
            "last_run_at": self.last_run_at,
            "last_run_status": self.last_run_status,
            "last_proposed_count": self.last_proposed_count,
            "last_skipped_count": self.last_skipped_count,
            "consented_at": self.consented_at,
            "revoked_at": self.revoked_at,
            "revision": self.revision,
            "allow_model_inference": False,
        }


@dataclass(frozen=True)
class OwnerExtractionResult:
    """Structured receipt for one owner's deterministic extraction run."""

    owner_identity_id: str
    status: ExtractionRunStatus
    consented: bool
    proposed_count: int
    skipped_count: int
    memories_scanned: int
    connector_items_scanned: int
    watermarks_advanced: bool
    allow_model_inference: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "consented": self.consented,
            "proposed_count": self.proposed_count,
            "skipped_count": self.skipped_count,
            "memories_scanned": self.memories_scanned,
            "connector_items_scanned": self.connector_items_scanned,
            "watermarks_advanced": self.watermarks_advanced,
            "allow_model_inference": self.allow_model_inference,
        }


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso_utc(value: datetime | None) -> str | None:
    normalized = _as_utc(value)
    return normalized.isoformat() if normalized is not None else None


def _consent_projection(
    owner_identity_id: str,
    row: EntityWikiExtractionState | None,
) -> OwnerExtractionConsent:
    if row is None:
        return OwnerExtractionConsent(
            owner_identity_id=owner_identity_id,
            enabled=False,
            default_entity_id=None,
            include_memory=True,
            include_connector_items=True,
            memory_watermark_at=None,
            memory_watermark_id=None,
            connector_watermark_at=None,
            connector_watermark_id=None,
            last_run_at=None,
            last_run_status=None,
            last_proposed_count=0,
            last_skipped_count=0,
            consented_at=None,
            revoked_at=None,
            revision=0,
        )
    return OwnerExtractionConsent(
        owner_identity_id=row.owner_identity_id,
        enabled=bool(row.enabled),
        default_entity_id=row.default_entity_id,
        include_memory=bool(row.include_memory),
        include_connector_items=bool(row.include_connector_items),
        memory_watermark_at=_iso_utc(row.memory_watermark_at),
        memory_watermark_id=row.memory_watermark_id,
        connector_watermark_at=_iso_utc(row.connector_watermark_at),
        connector_watermark_id=row.connector_watermark_id,
        last_run_at=_iso_utc(row.last_run_at),
        last_run_status=row.last_run_status,
        last_proposed_count=int(row.last_proposed_count),
        last_skipped_count=int(row.last_skipped_count),
        consented_at=_iso_utc(row.consented_at),
        revoked_at=_iso_utc(row.revoked_at),
        revision=int(row.revision),
    )


async def get_extraction_consent(operator: Any) -> dict[str, Any]:
    """Read the authenticated operator's daily extraction consent and watermark state."""
    async with get_session() as db:
        owner = await _owner(db, operator)
        row = await db.get(EntityWikiExtractionState, owner)
        return _consent_projection(owner, row).to_dict()


async def set_extraction_consent_in_session(
    db: AsyncSession,
    owner_identity_id: str,
    actor: str,
    *,
    enabled: bool,
    default_entity_id: str | None = None,
    update_default_entity: bool = False,
    include_memory: bool | None = None,
    include_connector_items: bool | None = None,
) -> dict[str, Any]:
    """Persist per-owner opt-in consent for zero-LLM daily entity-wiki extraction."""
    if not isinstance(enabled, bool):
        raise FactReviewError("extraction_consent_invalid", 422)
    if include_memory is not None and not isinstance(include_memory, bool):
        raise FactReviewError("extraction_consent_invalid", 422)
    if include_connector_items is not None and not isinstance(include_connector_items, bool):
        raise FactReviewError("extraction_consent_invalid", 422)

    if update_default_entity and default_entity_id is not None:
        await _entity_for_owner(db, owner_identity_id, default_entity_id)

    now = get_clock().now(timezone.utc)
    row = await db.get(EntityWikiExtractionState, owner_identity_id)
    if row is None:
        if default_entity_id is not None and not update_default_entity:
            await _entity_for_owner(db, owner_identity_id, default_entity_id)
        row = EntityWikiExtractionState(
            owner_identity_id=owner_identity_id,
            enabled=enabled,
            default_entity_id=default_entity_id,
            include_memory=True if include_memory is None else bool(include_memory),
            include_connector_items=True if include_connector_items is None else bool(include_connector_items),
            consented_at=now if enabled else None,
            revoked_at=None if enabled else now,
            revision=1,
            updated_at=now,
        )
        db.add(row)
    else:
        prior_enabled = bool(row.enabled)
        row.enabled = enabled
        if update_default_entity:
            row.default_entity_id = default_entity_id
        elif default_entity_id is not None:
            await _entity_for_owner(db, owner_identity_id, default_entity_id)
            row.default_entity_id = default_entity_id
        if include_memory is not None:
            row.include_memory = bool(include_memory)
        if include_connector_items is not None:
            row.include_connector_items = bool(include_connector_items)
        if enabled and not prior_enabled:
            row.consented_at = now
            row.revoked_at = None
        elif not enabled and prior_enabled:
            row.revoked_at = now
        row.revision += 1
        row.updated_at = now
        db.add(row)

    await db.flush()
    _audit(
        db,
        actor=actor,
        event_type="entity_wiki_extraction_consent_updated",
        summary="Entity wiki daily extraction consent updated",
        details={
            "enabled": bool(row.enabled),
            "default_entity_id": row.default_entity_id,
            "include_memory": bool(row.include_memory),
            "include_connector_items": bool(row.include_connector_items),
            "revision": row.revision,
        },
    )
    return _consent_projection(owner_identity_id, row).to_dict()


async def set_extraction_consent(
    operator: Any,
    *,
    enabled: bool,
    default_entity_id: str | None = None,
    update_default_entity: bool = False,
    include_memory: bool | None = None,
    include_connector_items: bool | None = None,
) -> dict[str, Any]:
    """Update the authenticated operator's daily extraction consent and preferences."""
    async with get_session() as db:
        await _writer(db)
        owner = await _owner(db, operator)
        return await set_extraction_consent_in_session(
            db,
            owner,
            operator.principal.principal_id,
            enabled=enabled,
            default_entity_id=default_entity_id,
            update_default_entity=update_default_entity,
            include_memory=include_memory,
            include_connector_items=include_connector_items,
        )


def _after_watermark(
    ts_col: Any,
    id_col: Any,
    watermark_at: datetime | None,
    watermark_id: str | None,
) -> Any | None:
    if watermark_at is None:
        return None
    if watermark_id:
        return or_(ts_col > watermark_at, and_(ts_col == watermark_at, id_col > watermark_id))
    return ts_col > watermark_at


async def _owner_session_and_principal_scopes(
    db: AsyncSession,
    owner_identity_id: str,
) -> tuple[list[str], list[str]]:
    rows = (
        await db.execute(
            select(
                col(OperatorSession.id),
                col(OperatorSession.principal_id),
                col(OperatorSession.legacy_owner_principal_id),
            ).where(col(OperatorSession.operator_identity_id) == owner_identity_id)
        )
    ).all()
    session_ids: set[str] = set()
    principal_ids: set[str] = set()
    for sess_id, principal_id, legacy_id in rows:
        if sess_id:
            session_ids.add(str(sess_id))
        if principal_id:
            principal_ids.add(str(principal_id))
        if legacy_id:
            principal_ids.add(str(legacy_id))
    return sorted(session_ids), sorted(principal_ids)


async def extract_proposals_for_owner_in_session(
    db: AsyncSession,
    owner_identity_id: str,
    *,
    actor: str = f"service:scheduler:{ENTITY_WIKI_DAILY_EXTRACT_JOB_ID}",
    max_memories: int = MAX_DAILY_SCAN_MEMORIES,
    max_connector_items: int = MAX_DAILY_SCAN_CONNECTOR_ITEMS,
    max_proposals: int = MAX_DAILY_PROPOSALS_PER_OWNER,
) -> OwnerExtractionResult:
    """Run one bounded, zero-LLM proposal-only pass for a single owner inside ``db``.

    Strictly a no-op when consent is absent or ``enabled=False`` (zero proposals
    created, zero watermark movement).
    """
    state = await db.get(EntityWikiExtractionState, owner_identity_id)
    if state is None or not state.enabled:
        return OwnerExtractionResult(
            owner_identity_id=owner_identity_id,
            status=ExtractionRunStatus.CONSENT_DISABLED,
            consented=False,
            proposed_count=0,
            skipped_count=0,
            memories_scanned=0,
            connector_items_scanned=0,
            watermarks_advanced=False,
        )

    bounded_memories = max(0, min(int(max_memories), MAX_DAILY_SCAN_MEMORIES))
    bounded_connector = max(0, min(int(max_connector_items), MAX_DAILY_SCAN_CONNECTOR_ITEMS))
    bounded_proposals = max(1, min(int(max_proposals), MAX_DAILY_PROPOSALS_PER_OWNER))

    now = get_clock().now(timezone.utc)
    default_entity_id: str | None = None
    if state.default_entity_id and await _is_entity_anchored_for_owner(
        db, owner_identity_id, state.default_entity_id
    ):
        default_entity_id = state.default_entity_id

    session_ids, principal_ids = await _owner_session_and_principal_scopes(db, owner_identity_id)
    proposed_count = 0
    skipped_count = 0
    memories_scanned = 0
    connector_items_scanned = 0
    watermarks_advanced = False
    hit_cap = False
    seen_unanchored_memory = False
    has_pending_connector_items = False

    def _chunked_in(column: Any, values: list[str]) -> Any:
        chunks = _chunked(values, _SQLITE_IN_CHUNK)
        if len(chunks) == 1:
            return column.in_(chunks[0])
        return or_(*(column.in_(chunk) for chunk in chunks))

    _SKIPPABLE_PROPOSAL_CODES = frozenset({
        "fact_claim_already_active",
        "fact_claim_pending",
        "fact_request_conflict",
        "fact_source_excerpt_invalid",
    })

    # 1. Scan new owned active Memory records past the composite watermark.
    if state.include_memory and session_ids and bounded_memories > 0:
        tombstoned = exists(
            select(1).where(col(MemoryTombstone.memory_id) == col(Memory.id))
        )
        mem_stmt = select(Memory).where(
            _chunked_in(col(Memory.source_session_id), session_ids),
            col(Memory.status) == MemoryStatus.active,
            col(Memory.content) != _FORGOTTEN_MEMORY_SENTINEL,
            ~tombstoned,
        )
        wm_clause = _after_watermark(
            col(Memory.created_at),
            col(Memory.id),
            state.memory_watermark_at,
            state.memory_watermark_id,
        )
        if wm_clause is not None:
            mem_stmt = mem_stmt.where(wm_clause)
        memories = list(
            (
                await db.scalars(
                    mem_stmt.order_by(col(Memory.created_at), col(Memory.id)).limit(bounded_memories)
                )
            ).all()
        )
        for memory in memories:
            if proposed_count >= bounded_proposals:
                hit_cap = True
                break
            target_entity_id: str | None = None
            if memory.subject_entity_id and await _is_entity_anchored_for_owner(
                db, owner_identity_id, memory.subject_entity_id
            ):
                target_entity_id = memory.subject_entity_id
            elif default_entity_id is not None:
                target_entity_id = default_entity_id

            memories_scanned += 1
            if target_entity_id is None:
                # Hold the watermark before this unanchored memory so enabling a default
                # entity later picks it up cleanly (even if later memories in the batch are anchored).
                seen_unanchored_memory = True
                skipped_count += 1
                continue

            candidates = extract_facts_from_memory_records(
                [memory],
                entity_id=target_entity_id,
                max_candidates=_MAX_CANDIDATES_PER_RECORD,
            )
            record_incomplete = False
            for candidate in candidates:
                if proposed_count >= bounded_proposals:
                    hit_cap = True
                    record_incomplete = True
                    break
                try:
                    staged = await propose_fact_in_session(db, owner_identity_id, actor, candidate)
                except FactReviewError as exc:
                    if exc.code in _SKIPPABLE_PROPOSAL_CODES:
                        skipped_count += 1
                        continue
                    raise
                if staged.get("replayed"):
                    skipped_count += 1
                else:
                    proposed_count += 1

            if record_incomplete:
                break
            if not seen_unanchored_memory:
                state.memory_watermark_at = memory.created_at
                state.memory_watermark_id = memory.id
                watermarks_advanced = True

    # 2. Scan new owned live ConnectorEvidence records past the composite watermark.
    if state.include_connector_items and principal_ids and bounded_connector > 0 and not hit_cap:
        conn_stmt = select(ConnectorEvidence).where(
            _chunked_in(col(ConnectorEvidence.owner_principal_id), principal_ids),
            col(ConnectorEvidence.body_cipher).is_not(None),
            col(ConnectorEvidence.purged_at).is_(None),
        )
        wm_clause = _after_watermark(
            col(ConnectorEvidence.created_at),
            col(ConnectorEvidence.evidence_id),
            state.connector_watermark_at,
            state.connector_watermark_id,
        )
        if wm_clause is not None:
            conn_stmt = conn_stmt.where(wm_clause)

        if default_entity_id is None:
            pending_ev_id = await db.scalar(
                select(col(ConnectorEvidence.evidence_id))
                .where(
                    _chunked_in(col(ConnectorEvidence.owner_principal_id), principal_ids),
                    col(ConnectorEvidence.body_cipher).is_not(None),
                    col(ConnectorEvidence.purged_at).is_(None),
                    *([wm_clause] if wm_clause is not None else []),
                )
                .limit(1)
            )
            has_pending_connector_items = pending_ev_id is not None
        else:
            evidence_rows = list(
                (
                    await db.scalars(
                        conn_stmt.order_by(
                            col(ConnectorEvidence.created_at),
                            col(ConnectorEvidence.evidence_id),
                        ).limit(bounded_connector)
                    )
                ).all()
            )
            for evidence in evidence_rows:
                if proposed_count >= bounded_proposals:
                    hit_cap = True
                    break
                connector_items_scanned += 1
                decrypted = await _decrypt_connector_evidence_in_session(db, evidence)
                if decrypted is None:
                    skipped_count += 1
                    state.connector_watermark_at = evidence.created_at
                    state.connector_watermark_id = evidence.evidence_id
                    watermarks_advanced = True
                    continue
                candidates = extract_facts_from_connector_evidence(
                    evidence.evidence_id,
                    decrypted,
                    entity_id=default_entity_id,
                    connector_id=evidence.connector_id,
                    max_candidates=_MAX_CANDIDATES_PER_RECORD,
                )
                record_incomplete = False
                for candidate in candidates:
                    if proposed_count >= bounded_proposals:
                        hit_cap = True
                        record_incomplete = True
                        break
                    try:
                        staged = await propose_fact_in_session(db, owner_identity_id, actor, candidate)
                    except FactReviewError as exc:
                        if exc.code in _SKIPPABLE_PROPOSAL_CODES:
                            skipped_count += 1
                            continue
                        raise
                    if staged.get("replayed"):
                        skipped_count += 1
                    else:
                        proposed_count += 1
                if record_incomplete:
                    break
                state.connector_watermark_at = evidence.created_at
                state.connector_watermark_id = evidence.evidence_id
                watermarks_advanced = True

    if hit_cap:
        status = ExtractionRunStatus.PARTIAL
    elif default_entity_id is None and (seen_unanchored_memory or has_pending_connector_items):
        status = ExtractionRunStatus.NO_ANCHORED_ENTITY
    else:
        status = ExtractionRunStatus.SUCCEEDED

    state.last_run_at = now
    state.last_run_status = status.value
    state.last_proposed_count = proposed_count
    state.last_skipped_count = skipped_count
    state.updated_at = now
    db.add(state)
    await db.flush()

    return OwnerExtractionResult(
        owner_identity_id=owner_identity_id,
        status=status,
        consented=True,
        proposed_count=proposed_count,
        skipped_count=skipped_count,
        memories_scanned=memories_scanned,
        connector_items_scanned=connector_items_scanned,
        watermarks_advanced=watermarks_advanced,
        allow_model_inference=False,
    )


async def extract_proposals_for_owner(
    owner_identity_id: str,
    *,
    max_memories: int = MAX_DAILY_SCAN_MEMORIES,
    max_connector_items: int = MAX_DAILY_SCAN_CONNECTOR_ITEMS,
    max_proposals: int = MAX_DAILY_PROPOSALS_PER_OWNER,
) -> OwnerExtractionResult:
    """Run one fenced, zero-LLM extraction pass for a single owner in its own transaction."""
    async with get_session() as db:
        await _writer(db)
        result = await extract_proposals_for_owner_in_session(
            db,
            owner_identity_id,
            max_memories=max_memories,
            max_connector_items=max_connector_items,
            max_proposals=max_proposals,
        )
    return result


async def run_entity_wiki_daily_extract_proposals() -> dict[str, Any]:
    """Scheduled daily entry point: extract PENDING_REVIEW proposals for consented owners only.

    Zero LLM inference (``allow_model_inference=False``). Owners who have not
    opted in (default ``False``) are never scanned and their watermarks never move.
    """
    started_at = get_clock().perf_counter()
    owners_checked = 0
    owners_consented = 0
    proposed_total = 0
    skipped_total = 0
    failed_count = 0

    try:
        if current_tick() is not None:
            async with get_session() as fence_db:
                await assert_tick_fence(fence_db)

        async with get_session() as db:
            owner_ids = list(
                (
                    await db.scalars(
                        select(col(OperatorIdentity.id))
                        .join(
                            EntityWikiExtractionState,
                            col(EntityWikiExtractionState.owner_identity_id)
                            == col(OperatorIdentity.id),
                        )
                        .where(
                            col(OperatorIdentity.revoked_at).is_(None),
                            col(EntityWikiExtractionState.enabled).is_(True),
                        )
                        .order_by(col(OperatorIdentity.id))
                    )
                ).all()
            )

        for owner_id in owner_ids:
            owners_checked += 1
            try:
                if current_tick() is not None:
                    async with get_session() as fence_db:
                        await assert_tick_fence(fence_db)
                with fenced_step():
                    result = await extract_proposals_for_owner(owner_id)
                if result.consented:
                    owners_consented += 1
                proposed_total += result.proposed_count
                skipped_total += result.skipped_count
            except LifecycleBlocked:
                raise
            except Exception:
                failed_count += 1
                logger.exception("%s failed for one owner", ENTITY_WIKI_DAILY_EXTRACT_JOB_ID)

        summary: dict[str, Any] = {
            "owners_checked": owners_checked,
            "owners_consented": owners_consented,
            "proposed_count": proposed_total,
            "skipped_count": skipped_total,
            "failed_count": failed_count,
            "allow_model_inference": False,
            "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
        }
        await log_scheduler_job_event(
            job_name=ENTITY_WIKI_DAILY_EXTRACT_JOB_ID,
            outcome="succeeded" if failed_count == 0 else "failed",
            details=summary,
        )
        return summary
    except LifecycleBlocked as exc:
        await log_scheduler_job_event(
            job_name=ENTITY_WIKI_DAILY_EXTRACT_JOB_ID,
            outcome="blocked",
            details={
                "reason": exc.reason_code,
                "owners_checked": owners_checked,
                "owners_consented": owners_consented,
                "proposed_count": proposed_total,
                "allow_model_inference": False,
                "duration_ms": int((get_clock().perf_counter() - started_at) * 1000),
            },
        )
        raise


__all__ = [
    "ENTITY_WIKI_DAILY_EXTRACT_JOB_ID",
    "ExtractionRunStatus",
    "MAX_DAILY_PROPOSALS_PER_OWNER",
    "MAX_DAILY_SCAN_CONNECTOR_ITEMS",
    "MAX_DAILY_SCAN_MEMORIES",
    "OwnerExtractionConsent",
    "OwnerExtractionResult",
    "extract_proposals_for_owner",
    "extract_proposals_for_owner_in_session",
    "get_extraction_consent",
    "run_entity_wiki_daily_extract_proposals",
    "set_extraction_consent",
    "set_extraction_consent_in_session",
]

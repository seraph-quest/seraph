"""Private journal persistence owned by the selected Cordis Coach service."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from threading import Event
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.ownership import require_current_operator_identity
from src.auth.service import AuthenticatedOperator
from src.coach.keel_import import KeelImportInputError, KeelRecord, KeelSnapshot, KeelThread, decode_keel_file
from src.db.coach_models import CoachJournalItem, CoachKeelImport
from src.db.engine import get_session
from src.db.models import AuditEvent, OperatorIdentity
from src.goals.contracts import CoachGoalWriteGrant, CoachImportedGoal
from src.goals.repository import goal_repository
from src.runtime_plugins.capability_seams import SeamActivation
from src.runtime_plugins.coach_seam import coach_seam, require_current
from src.security.trust_contract import AuthorityGrant, PrincipalType
from src.utils.background import track_task
from src.utils.clock import get_clock

class CoachJournalAccessDenied(PermissionError):
    pass


class CoachImportConflict(ValueError):
    pass


class CoachImportReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    disposition: Literal["imported", "already_imported"]
    counts: dict[str, int]


async def _current_owner(db: AsyncSession, operator: AuthenticatedOperator) -> str:
    principal = operator.principal
    if (
        principal.principal_type is not PrincipalType.OPERATOR
        or not principal.authenticated
        or principal.revoked
        or AuthorityGrant.CAPABILITY_EXECUTE not in principal.grants
    ):
        raise CoachJournalAccessDenied("coach_operator_required")
    identity = await require_current_operator_identity(db, operator)
    return identity.id


TrashCollection = Literal["records", "threads"]
TRASH_RETENTION_DEFAULT_DAYS = 30
DAY_MS = 86_400_000
MAX_TRASH_RETENTION_DAYS = (2 ** 63 - 1) // DAY_MS
_RETENTION_KEY = "trash_retention_days"


@dataclass(frozen=True)
class TrashItem:
    collection: TrashCollection
    document: KeelRecord | KeelThread
    deleted_at: int
    revision: int


@dataclass(frozen=True)
class DecisionCalibration:
    total: int
    reviewed: int
    brier: float | None


class CoachJournalProvider:
    """Retained Python service owned by the active Cordis Coach composition."""

    def __init__(self, activation: SeamActivation) -> None:
        self.activation = activation

    def _require_active(self) -> None:
        coach_seam.require()
        if not coach_seam.owns_journal(self):
            raise CoachImportConflict("coach_owner_changed")

    async def import_keel_file(self, operator: AuthenticatedOperator, payload: bytes) -> CoachImportReceipt:
        self._require_active()
        # This is read-only CPU work. A cancelled request never reaches a
        # canonical writer after the private snapshot has been parsed.
        cancellation = Event()
        worker = track_task(
            asyncio.to_thread(decode_keel_file, payload, cancelled=cancellation.is_set),
            name="coach_keel_decode",
        )
        try:
            snapshot = await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancellation.set()
            with suppress(KeelImportInputError):
                await worker
            raise
        return await self.import_keel_snapshot(operator, snapshot)

    async def import_keel_snapshot(
        self,
        operator: AuthenticatedOperator,
        snapshot: KeelSnapshot,
    ) -> CoachImportReceipt:
        """Import one reviewed snapshot atomically, through Coach and the Goals owner."""
        self._require_active()
        fingerprint = snapshot.fingerprint()
        counts = snapshot.import_counts()
        async with get_session() as db:
            # Owner, credential, existing receipt and effects share the same writer.
            # Taking it before checks serializes against revocation and cutover.
            await db.execute(text("BEGIN IMMEDIATE"))
            activation = await require_current(db)
            owner = await _current_owner(db, operator)
            original = await db.get(CoachKeelImport, owner)
            if original is not None:
                if original.source_fingerprint != fingerprint:
                    raise CoachImportConflict("coach_keel_different_source_already_imported")
                return CoachImportReceipt(
                    disposition="already_imported",
                    counts=json.loads(original.counts_json),
                )

            goals = tuple(
                CoachImportedGoal(
                    source_id=row.id,
                    title=row.title,
                    status="abandoned" if row.deleted_at is not None else "completed" if row.status == "done" else "active",
                    due_at=row.due_at,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                )
                for row in snapshot.records if row.type == "goal"
            )
            goal_links = await goal_repository.import_coach_goals(db, operator, CoachGoalWriteGrant(
                owner_identity_id=owner,
                principal_id=operator.principal.principal_id,
                operator_session_id=operator.session_id,
                goals=goals,
            )) if goals else {}

            for collection in ("threads", "records", "principle_outcomes", "practice", "activity", "kv"):
                for row in getattr(snapshot, collection):
                    item_key = row.key if collection == "kv" else row.id
                    goal_id = goal_links.get(item_key) if collection == "records" else None
                    db.add(CoachJournalItem(
                        owner_identity_id=owner,
                        collection="goal_import_links" if goal_id else collection,
                        item_key=item_key,
                        document_json=row.model_dump_json(),
                        deleted_at=getattr(row, "deleted_at", None),
                        goal_id=goal_id,
                    ))

            db.add(CoachKeelImport(
                owner_identity_id=owner,
                source_fingerprint=fingerprint,
                counts_json=json.dumps(counts),
            ))
            db.add(AuditEvent(
                actor=operator.principal.principal_id,
                event_type="coach_keel_imported",
                summary="Imported the operator's Keel journal",
                details_json=json.dumps({"counts": counts}),
            ))
            await db.flush()
            # The in-process seam can drain while the owner row is writer-fenced.
            self._require_active()
            if await require_current(db) != activation:
                raise CoachImportConflict("coach_owner_changed")
            return CoachImportReceipt(disposition="imported", counts=counts)


    async def read_record(
        self,
        operator: AuthenticatedOperator,
        record_id: str,
    ) -> KeelRecord | None:
        """Read an active journal record; Goal links live in their own collection."""
        self._require_active()
        async with get_session() as db:
            # Linearize private readback against revocation and owner cutover.
            # A WAL read-only snapshot could outlive both changes.
            await db.execute(text("BEGIN IMMEDIATE"))
            activation = await require_current(db)
            owner = await _current_owner(db, operator)
            row = await db.scalar(select(CoachJournalItem).where(
                CoachJournalItem.owner_identity_id == owner,
                CoachJournalItem.collection == "records",
                CoachJournalItem.item_key == record_id,
                CoachJournalItem.deleted_at.is_(None),
            ))
            self._require_active()
            if await require_current(db) != activation:
                raise CoachImportConflict("coach_owner_changed")
            return KeelRecord.model_validate_json(row.document_json) if row is not None else None


    async def search_records(
        self,
        operator: AuthenticatedOperator,
        query: str,
        *,
        limit: int = 50,
    ) -> list[KeelRecord]:
        """Search only the active journal records of the current operator."""
        self._require_active()
        words = re.findall(r"[^\W_]+", query[:512])[:20]
        match = " AND ".join(f'"{word}"' for word in words)
        async with get_session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            activation = await require_current(db)
            owner = await _current_owner(db, operator)
            if not match:
                return []
            rows = (await db.execute(text("""
                SELECT journal.document_json
                FROM coach_journal_fts
                JOIN coach_journal_items AS journal
                  ON journal.owner_identity_id = coach_journal_fts.owner_identity_id
                 AND journal.item_key = coach_journal_fts.item_key
                WHERE coach_journal_fts MATCH :query AND journal.owner_identity_id = :owner
                  AND journal.collection = 'records' AND journal.deleted_at IS NULL
                ORDER BY bm25(coach_journal_fts), journal.item_key
                LIMIT :limit
            """), {"query": match, "owner": owner, "limit": min(max(limit, 1), 100)})).scalars()
            records = [KeelRecord.model_validate_json(raw) for raw in rows]
            self._require_active()
            if await require_current(db) != activation:
                raise CoachImportConflict("coach_owner_changed")
            return records


    @asynccontextmanager
    async def _operator_transaction(self, operator: AuthenticatedOperator):
        self._require_active()
        async with get_session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            activation = await require_current(db)
            owner = await _current_owner(db, operator)
            yield db, owner
            self._require_active()
            if await require_current(db) != activation:
                raise CoachImportConflict("coach_owner_changed")

    async def move_to_trash(
        self,
        operator: AuthenticatedOperator,
        collection: TrashCollection,
        item_key: str,
        *,
        discard_draft: bool = False,
    ) -> TrashItem | None:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, collection, item_key))
            if row is None:
                return None
            value = _trash_document(collection, row.document_json)
            if discard_draft and (not isinstance(value, KeelRecord) or value.confirmed):
                raise CoachImportConflict("coach_record_is_not_draft")
            if row.deleted_at is None:
                row.deleted_at = int(get_clock().time() * 1000)
                row.revision += 1
                value = value.model_copy(update={"deleted_at": row.deleted_at})
                row.document_json = value.model_dump_json()
            return TrashItem(collection=collection, document=value, deleted_at=row.deleted_at, revision=row.revision)

    async def list_trash(self, operator: AuthenticatedOperator, *, limit: int = 100) -> list[TrashItem]:
        async with self._operator_transaction(operator) as (db, owner):
            rows = (
                await db.execute(
                    select(CoachJournalItem)
                    .where(CoachJournalItem.owner_identity_id == owner,
                           CoachJournalItem.collection.in_(("records", "threads")),
                           CoachJournalItem.deleted_at.is_not(None))
                    .order_by(CoachJournalItem.deleted_at.desc(), CoachJournalItem.collection, CoachJournalItem.item_key)
                    .limit(min(max(limit, 1), 100)),
                )
            ).scalars()
            return [
                TrashItem(row.collection, _trash_document(row.collection, row.document_json), row.deleted_at, row.revision)
                for row in rows
            ]

    async def restore_trash(
        self, operator: AuthenticatedOperator, collection: TrashCollection, item_key: str, *, revision: int,
    ) -> KeelRecord | KeelThread | None:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, collection, item_key))
            if row is None or row.deleted_at is None or row.revision != revision:
                return None
            document = _trash_document(collection, row.document_json).model_copy(update={"deleted_at": None})
            row.deleted_at = None
            row.revision += 1
            row.document_json = document.model_dump_json()
            return document

    async def keep_draft(self, operator: AuthenticatedOperator, item_key: str) -> KeelRecord | None:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "records", item_key))
            if row is None or row.deleted_at is not None:
                return None
            document = KeelRecord.model_validate_json(row.document_json)
            if document.confirmed:
                return document
            updated = document.model_copy(update={"confirmed": 1, "updated_at": int(get_clock().time() * 1000)})
            row.revision += 1
            row.document_json = updated.model_dump_json()
            return updated

    async def delete_trashed(
        self, operator: AuthenticatedOperator, collection: TrashCollection, item_key: str, *, revision: int,
    ) -> bool:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, collection, item_key))
            if row is None or row.deleted_at is None or row.revision != revision:
                return False
            await _remove_trashed_item(db, row)
            return True

    async def empty_trash(self, operator: AuthenticatedOperator) -> int:
        async with self._operator_transaction(operator) as (db, owner):
            rows = (await db.execute(
                select(CoachJournalItem).where(
                    CoachJournalItem.owner_identity_id == owner,
                    CoachJournalItem.collection.in_(("records", "threads")),
                    CoachJournalItem.deleted_at.is_not(None),
                )
            )).scalars()
            count = 0
            for row in rows:
                await _remove_trashed_item(db, row)
                count += 1
            return count

    async def trash_retention(self, operator: AuthenticatedOperator) -> int | None:
        async with self._operator_transaction(operator) as (db, owner):
            return await _trash_retention_days(db, owner)

    async def set_trash_retention(self, operator: AuthenticatedOperator, days: int | None) -> int | None:
        if days is not None and (type(days) is not int or not 1 <= days <= MAX_TRASH_RETENTION_DAYS):
            raise CoachImportConflict("coach_trash_retention_invalid")
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "settings", _RETENTION_KEY))
            value = json.dumps(days)
            if row is None:
                db.add(CoachJournalItem(
                    owner_identity_id=owner, collection="settings", item_key=_RETENTION_KEY,
                    document_json=value,
                ))
            else:
                row.document_json = value
            return days

    async def purge_expired_trash(self) -> int:
        """Execute the existing optional scheduler's Coach-owned retention effect."""
        self._require_active()
        async with get_session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            activation = await require_current(db)
            owners = (await db.execute(
                select(CoachJournalItem.owner_identity_id)
                .join(OperatorIdentity, OperatorIdentity.id == CoachJournalItem.owner_identity_id)
                .where(CoachJournalItem.collection.in_(("records", "threads")),
                       CoachJournalItem.deleted_at.is_not(None),
                       OperatorIdentity.revoked_at.is_(None))
                .distinct()
            )).scalars()
            now_ms = int(get_clock().time() * 1000)
            count = 0
            for owner in owners:
                days = await _trash_retention_days(db, owner)
                if days is None:
                    continue
                rows = (await db.execute(
                    select(CoachJournalItem)
                    .where(CoachJournalItem.owner_identity_id == owner,
                           CoachJournalItem.collection.in_(("records", "threads")),
                           CoachJournalItem.deleted_at <= now_ms - days * DAY_MS)
                    .order_by(CoachJournalItem.deleted_at, CoachJournalItem.collection, CoachJournalItem.item_key)
                    .limit(100)
                )).scalars()
                for row in rows:
                    await _remove_trashed_item(db, row)
                    count += 1
            if count:
                db.add(AuditEvent(
                    actor="service:coach-trash-retention", event_type="coach_trash_expired",
                    summary="Removed expired Coach Trash entries",
                    details_json=json.dumps({"count": count}),
                ))
            self._require_active()
            if await require_current(db) != activation:
                raise CoachImportConflict("coach_owner_changed")
            return count

    async def calibration(self, operator: AuthenticatedOperator) -> DecisionCalibration:
        async with self._operator_transaction(operator) as (db, owner):
            rows = (
                await db.execute(
                    select(CoachJournalItem.document_json)
                    .where(CoachJournalItem.owner_identity_id == owner,
                           CoachJournalItem.collection == "records",
                           CoachJournalItem.deleted_at.is_(None),
                           func.json_extract(CoachJournalItem.document_json, "$.type") == "decision",
                           func.json_extract(CoachJournalItem.document_json, "$.confirmed") == 1)
                )
            ).scalars()
            total = reviewed = 0
            squared_error = 0.0
            for raw in rows:
                row = KeelRecord.model_validate_json(raw)
                total += 1
                if row.status != "reviewed":
                    continue
                try:
                    data = json.loads(row.data)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(data, dict):
                    continue
                confidence = data.get("confidence_pct")
                hit = data.get("prediction_came_true")
                if type(confidence) not in (int, float) or not 0 <= confidence <= 100 or type(hit) is not bool:
                    continue
                reviewed += 1
                squared_error += (confidence / 100 - int(hit)) ** 2
            return DecisionCalibration(total, reviewed, squared_error / reviewed if reviewed >= 10 else None)


def _trash_document(collection: TrashCollection, raw: str) -> KeelRecord | KeelThread:
    model = KeelRecord if collection == "records" else KeelThread
    return model.model_validate_json(raw)


async def _remove_trashed_item(db: AsyncSession, row: CoachJournalItem) -> None:
    if row.collection == "records":
        await db.execute(delete(CoachJournalItem).where(
            CoachJournalItem.owner_identity_id == row.owner_identity_id,
            (
                (CoachJournalItem.collection == "principle_outcomes")
                & (func.json_extract(CoachJournalItem.document_json, "$.principle_id") == row.item_key)
            ) | (
                (CoachJournalItem.collection == "practice")
                & (func.json_extract(CoachJournalItem.document_json, "$.record_id") == row.item_key)
            ),
        ))
    await db.delete(row)


async def _trash_retention_days(db: AsyncSession, owner: str) -> int | None:
    row = await db.get(CoachJournalItem, (owner, "settings", _RETENTION_KEY))
    if row is None:
        return TRASH_RETENTION_DEFAULT_DAYS
    try:
        days = json.loads(row.document_json)
    except ValueError:
        raise CoachImportConflict("coach_trash_retention_invalid") from None
    if days is None or (type(days) is int and 1 <= days <= MAX_TRASH_RETENTION_DAYS):
        return days
    raise CoachImportConflict("coach_trash_retention_invalid")

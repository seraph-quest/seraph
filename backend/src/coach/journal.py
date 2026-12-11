"""Private journal persistence owned by the selected Cordis Coach service."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import suppress
from threading import Event
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.ownership import require_current_operator_identity
from src.auth.service import AuthenticatedOperator
from src.coach.keel_import import KeelImportInputError, KeelRecord, KeelSnapshot, decode_keel_file
from src.db.coach_models import CoachJournalItem, CoachKeelImport
from src.db.engine import get_session
from src.db.models import AuditEvent
from src.goals.contracts import CoachGoalWriteGrant, CoachImportedGoal
from src.goals.repository import goal_repository
from src.runtime_plugins.coach_seam import coach_seam, require_current
from src.security.trust_contract import AuthorityGrant, PrincipalType
from src.utils.background import track_task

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


class CoachJournalProvider:
    """Retained Python service owned by the active Cordis Coach composition."""

    def _require_active(self) -> None:
        if coach_seam.journal() is not self:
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

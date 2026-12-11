"""Private journal persistence owned by the selected Cordis Coach service."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.service import AuthenticatedOperator, authenticate_principal
from src.coach.keel_import import KeelRecord, KeelSnapshot
from src.db.coach_models import CoachJournalItem, CoachKeelImport
from src.db.engine import get_session
from src.db.models import AuditEvent, OperatorIdentity
from src.goals.contracts import CoachGoalWriteGrant, CoachImportedGoal
from src.goals.repository import goal_repository
from src.runtime_plugins.coach_seam import coach_seam, require_current
from src.security.trust_contract import AuthorityGrant, PrincipalType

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
    if principal.principal_type is not PrincipalType.OPERATOR or not principal.authenticated or principal.revoked:
        raise CoachJournalAccessDenied("coach_operator_required")
    live = await authenticate_principal(principal.principal_id, db=db)
    if (
        live.session_id != operator.session_id
        or live.ownership_continuity != "stable"
        or not live.operator_identity_id
        or operator.operator_identity_id != live.operator_identity_id
        or AuthorityGrant.CAPABILITY_EXECUTE not in live.principal.grants
    ):
        raise CoachJournalAccessDenied("coach_current_operator_required")
    identity = await db.get(OperatorIdentity, live.operator_identity_id)
    if identity is None or identity.revoked_at is not None:
        raise CoachJournalAccessDenied("coach_operator_identity_revoked")
    return identity.id


async def import_keel_snapshot(
    operator: AuthenticatedOperator,
    snapshot: KeelSnapshot,
) -> CoachImportReceipt:
    """Import one reviewed snapshot atomically, through Coach and the Goals owner."""
    coach_seam.require()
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
        goal_links = await goal_repository.import_coach_goals(db, CoachGoalWriteGrant(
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
        if await require_current(db) != activation:
            raise CoachImportConflict("coach_owner_changed")
        return CoachImportReceipt(disposition="imported", counts=counts)


async def read_keel_record(
    operator: AuthenticatedOperator,
    record_id: str,
) -> KeelRecord | None:
    """Read an active journal record; Goal links live in their own collection."""
    coach_seam.require()
    async with get_session() as db:
        # Explicit SQLite read snapshot keeps the auth and private row in the
        # same view even when implicit SELECT transactions are disabled.
        await db.execute(text("BEGIN"))
        activation = await require_current(db)
        owner = await _current_owner(db, operator)
        row = await db.scalar(select(CoachJournalItem).where(
            CoachJournalItem.owner_identity_id == owner,
            CoachJournalItem.collection == "records",
            CoachJournalItem.item_key == record_id,
            CoachJournalItem.deleted_at.is_(None),
        ))
        if await require_current(db) != activation:
            raise CoachImportConflict("coach_owner_changed")
        return KeelRecord.model_validate_json(row.document_json) if row is not None else None

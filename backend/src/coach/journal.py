"""Private journal persistence owned by the selected Cordis Coach service."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from threading import Event
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from config.settings import settings
from src.auth.ownership import require_current_operator_identity
from src.auth.service import AuthenticatedOperator
from src.coach.conversation_contracts import (
    CoachMessage, CoachProposal, CoachProposalBinding, CoachTurnAdoption, CoachTurnContext, CoachTurnInput, CoachTurnResult,
    StoredCoachProposal, StoredCoachTurn, canonical_digest,
)
from src.coach.conversation_modes import CoachMode, record_opening_mode, resolve_mode
from src.coach.evidence import (
    SETTING_KEY as EVIDENCE_SETTING_KEY, EvidencePreferences, EvidenceSource, SourceEvidence, collect_evidence,
    TurnWorkEvidence, evidence_preferences, evidence_purpose,
)
from src.coach.reply_limits import ReplyLimiter
from src.coach.opening_actions import operator_opening
from src.coach.checkin_delivery import (
    HELD_TYPE, CockpitCheckinClaim, CockpitHandoff, answer_exists, finish_cockpit_claim, held_id, paired_correlation, prepare_held, settle_held,
)
from src.coach.checkins import CheckinKind, RehearsalCandidate, checkin_answer_day, morning_principle
from src.coach.rhythm import activity_day
from src.coach.journal_contracts import (
    CheckinAnswer, CheckinPreferences, CoachExercise, CoachMorningFocus, JournalRecordKind, ManualExerciseInput, PracticeInput, PrincipleOutcomeInput, RecordHistory, RecordInput,
    RecordUpdate, RecordView, RhythmRule, RhythmSettings, RhythmState, ThreadSummary, ThreadView,
)
from src.coach.keel_import import (
    KeelActivity, KeelImportInputError, KeelPractice, KeelPrincipleOutcome, KeelRecord,
    KeelSnapshot, KeelThread, decode_keel_file,
)
from src.db.coach_models import CoachJournalItem, CoachKeelImport
from src.db.engine import get_session
from src.db.models import AuditEvent, OperatorIdentity
from src.goals.contracts import CoachGoalRestoreGrant, CoachGoalWriteGrant, CoachImportedGoal
from src.goals.repository import goal_repository
from src.runtime_plugins.capability_seams import SeamActivation
from src.runtime_plugins.coach_seam import coach_seam, require_current
from src.runtime_plugins.lifecycle import LifecycleBlocked, assert_tick_fence, current_tick
from src.runtime_plugins.ownership import SCHEDULER_DOMAIN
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
    from src.auth.coach_phone import CoachPhoneOperator, require_current_coach_phone_identity

    if isinstance(operator, CoachPhoneOperator):
        return await require_current_coach_phone_identity(db, operator)
    identity = await require_current_operator_identity(db, operator)
    return identity.id


TrashCollection = Literal["records", "threads", "goal_import_links"]
_TRASH_COLLECTIONS = ("records", "threads", "goal_import_links")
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
class TrashSnapshot:
    items: list[TrashItem]
    total: int
    confirmation_digest: str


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
                        goal_revision=1 if goal_id else None,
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

    async def work_evidence_settings(self, operator: AuthenticatedOperator) -> EvidencePreferences:
        async with self._operator_transaction(operator) as (db, owner):
            preferences, _ = await evidence_preferences(db, owner)
            return preferences

    async def set_work_evidence_source(
        self, operator: AuthenticatedOperator, source: EvidenceSource, enabled: bool,
    ) -> EvidencePreferences:
        async with self._operator_transaction(operator) as (db, owner):
            preferences, row = await evidence_preferences(db, owner)
            values = preferences.model_dump()
            if source not in values:
                raise CoachImportConflict("coach_evidence_source_invalid")
            if values[source] == enabled:
                return preferences
            values[source] = enabled
            preferences = EvidencePreferences.model_validate(values)
            if row:
                row.document_json = preferences.model_dump_json()
                row.revision += 1
            else:
                db.add(CoachJournalItem(
                    owner_identity_id=owner, collection="settings", item_key=EVIDENCE_SETTING_KEY,
                    document_json=preferences.model_dump_json(),
                ))
            db.add(AuditEvent(
                actor=operator.principal.principal_id,
                event_type="coach_evidence_source_changed",
                summary="Changed a Coach work evidence setting",
                details_json=json.dumps({"source": source, "enabled": enabled}),
            ))
            return preferences

    async def work_evidence(self, operator: AuthenticatedOperator) -> tuple[SourceEvidence, ...]:
        """Read current opt-ins and their summaries at one serialized authority boundary."""
        async with self._operator_transaction(operator) as (db, owner):
            return await collect_evidence(db, operator, owner, self.activation)

    async def create_record(self, operator: AuthenticatedOperator, request: RecordInput) -> RecordView:
        async with self._operator_transaction(operator) as (db, owner):
            return _insert_record(db, owner, request)

    async def list_records(
        self,
        operator: AuthenticatedOperator,
        *,
        kind: JournalRecordKind | None = None,
        drafts_only: bool = False,
        limit: int = 100,
    ) -> list[RecordView]:
        async with self._operator_transaction(operator) as (db, owner):
            query = select(CoachJournalItem.document_json, CoachJournalItem.revision).where(
                CoachJournalItem.owner_identity_id == owner,
                CoachJournalItem.collection == "records",
                CoachJournalItem.deleted_at.is_(None),
                func.json_extract(CoachJournalItem.document_json, "$.confirmed") == (0 if drafts_only else 1),
            )
            if kind is not None:
                query = query.where(func.json_extract(CoachJournalItem.document_json, "$.type") == kind)
            rows = (await db.execute(query.order_by(
                func.json_extract(CoachJournalItem.document_json, "$.updated_at").desc(),
                CoachJournalItem.item_key,
            ).limit(min(max(limit, 1), 100)))).all()
            return [RecordView(KeelRecord.model_validate_json(raw), revision) for raw, revision in rows]

    async def record_view(self, operator: AuthenticatedOperator, record_id: str) -> RecordView | None:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "records", record_id))
            if row is None or row.deleted_at is not None:
                return None
            return RecordView(KeelRecord.model_validate_json(row.document_json), row.revision)

    async def update_record(
        self, operator: AuthenticatedOperator, record_id: str, request: RecordUpdate,
    ) -> RecordView | None:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "records", record_id))
            if row is None or row.deleted_at is not None:
                return None
            if row.revision != request.expected_revision:
                raise CoachImportConflict("coach_record_revision_changed")
            record = KeelRecord.model_validate_json(row.document_json)
            if record.type != request.type:
                raise CoachImportConflict("coach_record_kind_changed")
            updated = record.model_copy(update={
                "title": request.title,
                "status": request.status,
                "data": _record_data(request),
                "due_at": request.due_at,
                "updated_at": int(get_clock().time() * 1000),
            })
            row.document_json = updated.model_dump_json()
            row.revision += 1
            if record.status != updated.status and updated.confirmed:
                if updated.type == "pain" and updated.status == "reflected":
                    _add_activity(db, owner, "reflect", updated.id)
                elif updated.type == "decision" and updated.status == "reviewed":
                    _add_activity(db, owner, "review", updated.id)
            return RecordView(updated, row.revision)

    async def add_practice(
        self, operator: AuthenticatedOperator, record_id: str, request: PracticeInput,
    ) -> KeelPractice:
        async with self._operator_transaction(operator) as (db, owner):
            await _require_kept_record(db, owner, record_id, {"principle", "self_image"})
            practice = KeelPractice(
                id=f"coach_{uuid4().hex}",
                record_id=record_id,
                kind=request.kind,
                note=request.note,
                thread_id=None,
                created_at=int(get_clock().time() * 1000),
            )
            db.add(CoachJournalItem(
                owner_identity_id=owner, collection="practice", item_key=practice.id,
                document_json=practice.model_dump_json(),
            ))
            _add_activity(db, owner, "rehearse" if practice.kind == "rehearsal" else "acted_as", record_id)
            return practice

    async def add_principle_outcome(
        self, operator: AuthenticatedOperator, record_id: str, request: PrincipleOutcomeInput,
    ) -> KeelPrincipleOutcome:
        async with self._operator_transaction(operator) as (db, owner):
            await _require_kept_record(db, owner, record_id, {"principle"})
            outcome = KeelPrincipleOutcome(
                id=f"coach_{uuid4().hex}",
                principle_id=record_id,
                worked=int(request.worked),
                note=request.note,
                thread_id=None,
                created_at=int(get_clock().time() * 1000),
            )
            db.add(CoachJournalItem(
                owner_identity_id=owner, collection="principle_outcomes", item_key=outcome.id,
                document_json=outcome.model_dump_json(),
            ))
            return outcome

    async def record_history(self, operator: AuthenticatedOperator, record_id: str) -> RecordHistory | None:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "records", record_id))
            if row is None or row.deleted_at is not None:
                return None
            if not KeelRecord.model_validate_json(row.document_json).confirmed:
                return RecordHistory(practice=[], outcomes=[])
            results = {}
            for collection, reference in (("practice", "$.record_id"), ("principle_outcomes", "$.principle_id")):
                results[collection] = (await db.execute(
                    select(CoachJournalItem.document_json)
                    .where(CoachJournalItem.owner_identity_id == owner, CoachJournalItem.collection == collection,
                           func.json_extract(CoachJournalItem.document_json, reference) == record_id)
                    .order_by(func.json_extract(CoachJournalItem.document_json, "$.created_at").desc(),
                              CoachJournalItem.item_key)
                    .limit(100),
                )).scalars().all()
            return RecordHistory(
                practice=[KeelPractice.model_validate_json(raw) for raw in results["practice"]],
                outcomes=[KeelPrincipleOutcome.model_validate_json(raw) for raw in results["principle_outcomes"]],
            )

    async def list_threads(self, operator: AuthenticatedOperator, *, limit: int = 100) -> list[ThreadSummary]:
        async with self._operator_transaction(operator) as (db, owner):
            document = CoachJournalItem.document_json
            rows = (await db.execute(
                select(
                    CoachJournalItem.item_key,
                    func.json_extract(document, "$.title"),
                    func.json_extract(document, "$.created_at"),
                    func.json_extract(document, "$.updated_at"),
                    func.json_extract(document, "$.mode"),
                    func.json_extract(document, "$.about_record"),
                )
                .where(CoachJournalItem.owner_identity_id == owner,
                       CoachJournalItem.collection == "threads",
                       CoachJournalItem.deleted_at.is_(None))
                .order_by(func.json_extract(document, "$.updated_at").desc(), CoachJournalItem.item_key)
                .limit(min(max(limit, 1), 100)),
            )).all()
            return [ThreadSummary(*row) for row in rows]

    async def read_thread(self, operator: AuthenticatedOperator, thread_id: str) -> KeelThread | None:
        view = await self.thread_view(operator, thread_id)
        return view.thread if view is not None else None

    async def thread_view(
        self, operator: AuthenticatedOperator, thread_id: str, *, include_work_evidence: bool = False,
    ) -> ThreadView | None:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "threads", thread_id))
            if row is None or row.deleted_at is not None:
                return None
            thread = KeelThread.model_validate_json(row.document_json)
            evidence = await _saved_turn_evidence(db, owner, thread) if include_work_evidence else None
            return ThreadView(await _project_confirmed_records(db, owner, thread), row.revision, evidence)

    async def prepare_turn(self, operator: AuthenticatedOperator, request: CoachTurnInput) -> CoachTurnContext:
        async with self._operator_transaction(operator) as (db, owner):
            replay = await _turn_replay(db, owner, request)
            if replay is not None:
                return CoachTurnContext(replay.mode, (), replay)
            row = await _current_turn_thread(db, owner, request)
            thread = KeelThread.model_validate_json(row.document_json) if row is not None else None
            record = await _opening_record(db, owner, request)
            mode = resolve_mode(
                request.text, _thread_mode(thread), record_opening_mode(record.type, record.status) if record else None,
            ).turn
            return CoachTurnContext(
                CoachMode.CAPTURE if request.pain_intensity is not None else mode,
                _thread_context(thread), about_record_title=record.title if record else None,
            )

    async def settle_turn(
        self, operator: AuthenticatedOperator, request: CoachTurnInput, generated_reply: str,
        proposed_record: RecordInput | None = None,
    ) -> CoachTurnResult:
        """Adopt only the final validated reply and private pending proposal."""
        async with self._operator_transaction(operator) as (db, owner):
            return await self._settle_turn_in_db(db, owner, operator, request, generated_reply, proposed_record)

    async def adopt_fenced_turn(
        self, db: AsyncSession, operator: AuthenticatedOperator, adoption: CoachTurnAdoption,
    ) -> CoachTurnResult:
        """Use the existing Cordis turn writer and commit with its job fence."""
        self._require_active()
        if await require_current(db) != self.activation:
            raise CoachImportConflict("coach_owner_changed")
        owner = await _current_owner(db, operator)
        return await self._settle_turn_in_db(
            db, owner, operator, adoption.request, adoption.generated_reply, adoption.proposed_record,
            authorized_opening=adoption.operator_opening,
        )

    async def _settle_turn_in_db(
        self, db: AsyncSession, owner: str, operator: AuthenticatedOperator, request: CoachTurnInput,
        generated_reply: str, proposed_record: RecordInput | None, *, authorized_opening: bool = False,
    ) -> CoachTurnResult:
        replay = await _turn_replay(db, owner, request)
        if replay is not None:
            return replay
        row = await _current_turn_thread(db, owner, request)
        thread = KeelThread.model_validate_json(row.document_json) if row is not None else None
        record = await _opening_record(db, owner, request)
        mode = resolve_mode(
            request.text, _thread_mode(thread), record_opening_mode(record.type, record.status) if record else None,
        )
        limiter = ReplyLimiter()
        limiter.feed(generated_reply)
        reply = limiter.finish()
        messages = _thread_messages(thread)
        if any(message.get("id") in (request.message_id, f"reply-{request.message_id}") for message in messages):
            raise CoachImportConflict("coach_turn_message_id_conflict")
        purpose = evidence_purpose(mode.turn)
        sources = await collect_evidence(db, operator, owner, self.activation) if purpose is not None else ()
        work_evidence = TurnWorkEvidence(purpose=purpose, sources=sources) if purpose is not None and sources else None
        for identity, role, content in (
            (request.message_id, "user", request.text),
            (f"reply-{request.message_id}", "assistant", reply),
        ):
            message = {"id": identity, "role": role, "parts": [{"type": "text", "text": content}]}
            if role == "assistant" and work_evidence is not None:
                # The actual data lives on the private turn receipt. An imported
                # Keel message cannot manufacture a trusted evidence snapshot.
                message["parts"].append({"type": "coach-work-evidence"})
            messages.append(message)
        transcript = json.dumps(messages, ensure_ascii=False, separators=(",", ":"))
        if len(transcript.encode()) > 1_048_576:
            raise CoachImportConflict("coach_conversation_full")
        now = int(get_clock().time() * 1000)
        revision = request.expected_revision + 1
        if row is None:
            new = KeelThread(
                id=request.thread_id, title=request.text.strip()[:64] or "Coach conversation",
                messages=transcript, mode=mode.sticky, created_at=now, updated_at=now,
                about_record=record.id if record else None,
            )
            row = CoachJournalItem(
                owner_identity_id=owner, collection="threads", item_key=request.thread_id,
                document_json=new.model_dump_json(),
            )
            db.add(row)
        else:
            row.document_json = thread.model_copy(update={
                "messages": transcript, "mode": mode.sticky, "updated_at": now,
            }).model_dump_json()
            row.revision = revision
        saved_record_id = None
        if authorized_opening:
            opening = operator_opening(request, mode.turn)
            if opening is None or opening.reply != reply or proposed_record is not None:
                raise CoachImportConflict("coach_opening_action_changed")
            saved = _insert_record(db, owner, opening.record, thread_id=request.thread_id)
            saved_record_id = saved.record.id
            messages[-1]["parts"].append({"type": "coach-record", "record_id": saved_record_id})
            updated = KeelThread.model_validate_json(row.document_json).model_copy(update={
                "messages": json.dumps(messages, ensure_ascii=False, separators=(",", ":")),
            })
            row.document_json = updated.model_dump_json()
        confirmation = None
        request_digest = canonical_digest(request.model_dump(mode="json"))
        if proposed_record is not None:
            if len(proposed_record.title.encode()) + len(_record_data(proposed_record).encode()) > 65_536:
                raise CoachImportConflict("coach_proposal_too_large")
            binding = CoachProposalBinding(
                proposal_id=f"coach_{uuid4().hex}", thread_id=request.thread_id, thread_revision=revision,
                message_id=request.message_id, message_digest=request_digest,
                session_id=operator.session_id, principal_id=operator.principal.principal_id,
                owner_epoch=self.activation.epoch, composition_digest=self.activation.composition_digest,
                record=proposed_record,
            )
            db.add(CoachJournalItem(
                owner_identity_id=owner, collection="conversation_proposals", item_key=binding.proposal_id,
                document_json=StoredCoachProposal(binding=binding).model_dump_json(),
            ))
            confirmation = CoachProposal(
                proposal_id=binding.proposal_id, confirmation_digest=binding.digest(), record=proposed_record,
            )
        result = CoachTurnResult(
            thread_id=request.thread_id, revision=revision, mode=mode.sticky,
            message_id=request.message_id, reply=reply, proposal=confirmation, record_id=saved_record_id,
            work_evidence=work_evidence,
        )
        db.add(CoachJournalItem(
            owner_identity_id=owner, collection="conversation_turns", item_key=_message_key(request.thread_id, request.message_id),
            document_json=StoredCoachTurn(request_digest=request_digest, result=result).model_dump_json(),
        ))
        return result

    async def confirm_proposal(
        self, operator: AuthenticatedOperator, proposal_id: str, confirmation_digest: str,
    ) -> RecordView:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "conversation_proposals", proposal_id))
            if row is None or row.deleted_at is not None:
                raise CoachImportConflict("coach_proposal_not_current")
            stored = StoredCoachProposal.model_validate_json(row.document_json)
            binding = stored.binding
            if (
                binding.proposal_id != proposal_id
                or not hmac.compare_digest(binding.digest(), confirmation_digest)
                or binding.principal_id != operator.principal.principal_id
                or binding.session_id != operator.session_id
                or binding.owner_epoch != self.activation.epoch
                or binding.composition_digest != self.activation.composition_digest
            ):
                raise CoachImportConflict("coach_proposal_confirmation_changed")
            if stored.record_id is not None:
                recorded = await db.get(CoachJournalItem, (owner, "records", stored.record_id))
                if recorded is None or recorded.deleted_at is not None or recorded.revision != 1:
                    raise CoachImportConflict("coach_proposal_already_consumed")
                return RecordView(KeelRecord.model_validate_json(recorded.document_json), recorded.revision)
            thread = await db.get(CoachJournalItem, (owner, "threads", binding.thread_id))
            turn = await db.get(CoachJournalItem, (owner, "conversation_turns", _message_key(
                binding.thread_id, binding.message_id,
            )))
            if (
                thread is None or thread.deleted_at is not None or thread.revision != binding.thread_revision
                or turn is None or turn.deleted_at is not None
                or StoredCoachTurn.model_validate_json(turn.document_json).request_digest != binding.message_digest
            ):
                raise CoachImportConflict("coach_proposal_source_changed")
            result = _insert_record(db, owner, binding.record, thread_id=binding.thread_id)
            row.document_json = stored.model_copy(update={"record_id": result.record.id}).model_dump_json()
            row.revision += 1
            return result

    async def activity_between(self, operator: AuthenticatedOperator, start: date, end: date) -> list[KeelActivity]:
        if end < start:
            raise CoachImportConflict("coach_activity_range_invalid")
        async with self._operator_transaction(operator) as (db, owner):
            record_id = func.json_extract(CoachJournalItem.document_json, "$.record_id")
            day = func.json_extract(CoachJournalItem.document_json, "$.day")
            record = aliased(CoachJournalItem)
            linked = select(record.item_key).where(
                record.owner_identity_id == owner,
                record.collection.in_(("records", "goal_import_links")),
                record.item_key == record_id,
                record.deleted_at.is_(None),
                func.json_extract(record.document_json, "$.confirmed") == 1,
            ).exists()
            rows = (await db.execute(
                select(CoachJournalItem.document_json)
                .where(CoachJournalItem.owner_identity_id == owner,
                       CoachJournalItem.collection == "activity",
                       day >= start.isoformat(), day <= end.isoformat(),
                       or_(record_id.is_(None), linked))
                .order_by(func.json_extract(CoachJournalItem.document_json, "$.at").desc(), CoachJournalItem.item_key)
                .limit(512),
            )).scalars()
            return [KeelActivity.model_validate_json(raw) for raw in rows]

    async def mark_exercise_done(
        self, operator: AuthenticatedOperator, request: ManualExerciseInput,
    ) -> KeelActivity:
        async with self._operator_transaction(operator) as (db, owner):
            return _add_activity(db, owner, request.exercise)

    async def checkin_preferences(self, operator: AuthenticatedOperator) -> CheckinPreferences:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "settings", "checkin_preferences"))
            return CheckinPreferences.model_validate_json(row.document_json) if row is not None else CheckinPreferences()

    async def set_checkin_preferences(
        self, operator: AuthenticatedOperator, preferences: CheckinPreferences,
    ) -> CheckinPreferences:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "settings", "checkin_preferences"))
            if row is None:
                db.add(CoachJournalItem(
                    owner_identity_id=owner, collection="settings", item_key="checkin_preferences",
                    document_json=preferences.model_dump_json(),
                ))
            else:
                row.document_json = preferences.model_dump_json()
                row.revision += 1
            return preferences

    async def checkin_answer(
        self, operator: AuthenticatedOperator, kind: CheckinKind, *, record: bool = False,
    ) -> CheckinAnswer:
        """Read or idempotently answer the current activity day without crossing owner scope."""
        async with self._operator_transaction(operator) as (db, owner):
            local_at = get_clock().now(_journal_zone())
            day = checkin_answer_day(kind, local_at)
            key = f"checkin:{kind.value}:{day.isoformat()}"
            answered = await answer_exists(db, owner, kind, day)
            if record and not answered:
                activity = _add_activity(db, owner, kind.value, local_at=local_at)
                db.add(CoachJournalItem(
                    owner_identity_id=owner, collection="checkin_answers", item_key=key,
                    document_json=activity.model_dump_json(),
                ))
            return CheckinAnswer(kind, day, answered or record)

    async def stage_held_checkins(self) -> None:
        self._require_active()
        tick = current_tick()
        if tick is None or tick.domain != SCHEDULER_DOMAIN:
            raise LifecycleBlocked("coach_checkins_scheduler_tick_required")
        async with get_session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            activation = await require_current(db)
            await assert_tick_fence(db)
            rows = (await db.execute(
                select(CoachJournalItem)
                .join(OperatorIdentity, OperatorIdentity.id == CoachJournalItem.owner_identity_id)
                .where(CoachJournalItem.collection == "settings",
                       CoachJournalItem.item_key == "checkin_preferences",
                       OperatorIdentity.revoked_at.is_(None))
            )).scalars()
            local_now = get_clock().now(_journal_zone())
            for row in rows:
                preferences = CheckinPreferences.model_validate_json(row.document_json)
                for kind in CheckinKind:
                    await prepare_held(db, row.owner_identity_id, kind, local_now, preferences)
            self._require_active()
            if await require_current(db) != activation:
                raise CoachImportConflict("coach_owner_changed")
            await assert_tick_fence(db)

    async def reserve_held_checkin(
        self, operator: AuthenticatedOperator,
    ) -> CockpitCheckinClaim | None:
        """Hand off one private cockpit reminder from the existing held store."""
        from src.observer.manager import context_manager

        # No journal read for missing, stale or busy local presence.
        if not context_manager.held_presence_available():
            return None
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "settings", "checkin_preferences"))
            if row is None:
                return None
            preferences = CheckinPreferences.model_validate_json(row.document_json)
            local_now = get_clock().now(_journal_zone())
            for kind in CheckinKind:
                plan = await prepare_held(db, owner, kind, local_now, preferences, present=True, stage=False)
                if plan.eligible and plan.day is not None and context_manager.held_presence_available():
                    return await settle_held(db, owner, kind, plan.day, cockpit=True)
            return None

    async def finish_cockpit_checkin(
        self, operator: AuthenticatedOperator, claim: CockpitCheckinClaim, outcome: CockpitHandoff,
    ) -> None:
        async with self._operator_transaction(operator) as (db, owner):
            await finish_cockpit_claim(db, owner, claim, outcome, get_clock().now(_journal_zone()))

    async def offer_native_checkin(
        self, operator: AuthenticatedOperator, *, device_id: str, pairing_id: str,
    ) -> None:
        """Transfer one staged item to the existing native outbox without consuming it."""
        from src.approval.runtime import reset_runtime_context, set_runtime_context
        from src.db.models import NativeNotificationOutbox
        from src.observer.manager import context_manager
        from src.observer.native_notification_queue import ACTIVE_STATUSES, NativeNotificationQueue

        principal = operator.principal.principal_id

        def can_offer() -> bool:
            return (
                context_manager.held_presence_available()
                and context_manager.coach_paired_input_is_current(principal, device_id, pairing_id)
            )

        if not can_offer():
            return
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "settings", "checkin_preferences"))
            if row is None:
                return
            preferences = CheckinPreferences.model_validate_json(row.document_json)
            local_now = get_clock().now(_journal_zone())
            for kind in CheckinKind:
                plan = await prepare_held(db, owner, kind, local_now, preferences, present=True, stage=False)
                if not plan.eligible or plan.day is None:
                    continue
                work_id = held_id(owner, kind)
                correlation = paired_correlation(plan.day, pairing_id)
                versions, active = (await db.execute(
                    select(func.count(NativeNotificationOutbox.id),
                           func.count(NativeNotificationOutbox.id).filter(NativeNotificationOutbox.status.in_(ACTIVE_STATUSES)))
                    .where(NativeNotificationOutbox.intervention_type == HELD_TYPE,
                           NativeNotificationOutbox.causation_id == work_id,
                           NativeNotificationOutbox.correlation_id == correlation)
                )).one()
                if active:
                    continue
                if not can_offer():
                    return
                # The canonical writer already proved the exact operator binding.
                # This carries no new tool, model or execution grant across the boundary.
                tokens = set_runtime_context(None, "high_risk", trust_principal=None)
                try:
                    await NativeNotificationQueue(max_attempts=1).enqueue(
                        intervention_id=None, intervention_type=HELD_TYPE, urgency=1,
                        title=f"{kind.value.title()} Coach check-in",
                        body="Your Coach check-in is ready in Seraph.",
                        owner_principal_id=operator.principal.principal_id,
                        operator_session_id=operator.session_id, device_id=device_id,
                        correlation_id=correlation, causation_id=work_id,
                        idempotency_key=f"{work_id}:{correlation}:{versions}", _db=db,
                    )
                finally:
                    reset_runtime_context(tokens)
                return

    async def morning_focus(self, operator: AuthenticatedOperator) -> CoachMorningFocus | None:
        async with self._operator_transaction(operator) as (db, owner):
            record = aliased(CoachJournalItem)
            evidence = aliased(CoachJournalItem)
            rehearsed = (select(func.max(func.json_extract(evidence.document_json, "$.created_at")))
                .where(evidence.owner_identity_id == owner, evidence.collection == "practice",
                       func.json_extract(evidence.document_json, "$.kind") == "rehearsal",
                       func.json_extract(evidence.document_json, "$.record_id") == record.item_key)
                .scalar_subquery())
            uses = (select(func.count(evidence.item_key))
                .where(evidence.owner_identity_id == owner, evidence.collection == "principle_outcomes",
                       func.json_extract(evidence.document_json, "$.principle_id") == record.item_key)
                .scalar_subquery())
            rows = (await db.execute(
                select(record.document_json, rehearsed, uses)
                .where(record.owner_identity_id == owner, record.collection == "records",
                       record.deleted_at.is_(None), func.json_extract(record.document_json, "$.confirmed") == 1,
                       func.json_extract(record.document_json, "$.type") == "principle",
                       func.json_extract(record.document_json, "$.status") == "active")
            )).all()
            records: dict[str, KeelRecord] = {}
            candidates = []
            for raw, last, count in rows:
                value = KeelRecord.model_validate_json(raw)
                records[value.id] = value
                candidates.append(RehearsalCandidate(value.id, True, True, last, count, value.updated_at))
            selected = morning_principle(candidates)
            if selected is not None:
                return CoachMorningFocus(selected, "principle", records[selected].title)
            fallback = await db.scalar(
                select(record.document_json)
                .where(record.owner_identity_id == owner, record.collection == "records",
                       record.deleted_at.is_(None), func.json_extract(record.document_json, "$.confirmed") == 1,
                       func.json_extract(record.document_json, "$.type") == "self_image",
                       func.json_extract(record.document_json, "$.status") != "retired")
                .order_by(func.json_extract(record.document_json, "$.updated_at").desc(), record.item_key)
                .limit(1)
            )
            if fallback is None:
                return None
            value = KeelRecord.model_validate_json(fallback)
            data = json.loads(value.data)
            statement = data.get("statement") if isinstance(data, dict) else None
            return CoachMorningFocus(value.id, "self_image", statement if isinstance(statement, str) else value.title)

    async def rhythm(self, operator: AuthenticatedOperator) -> RhythmState:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "settings", "rhythm"))
            return await _current_rhythm(db, owner, row)

    async def set_rhythm(self, operator: AuthenticatedOperator, rhythm: RhythmSettings) -> RhythmState:
        async with self._operator_transaction(operator) as (db, owner):
            # Preserve the original Keel keys behind the new operator setting.
            row = await db.get(CoachJournalItem, (owner, "settings", "rhythm"))
            previous = await _current_rhythm(db, owner, row)
            rules = _normalized_rhythm_rules(rhythm.rules)
            changed = {
                name for name in previous.rules.keys() | rules.keys()
                if previous.rules.get(name) != rules.get(name)
            }
            rest_days = tuple(sorted(rhythm.rest_days))
            if tuple(sorted(previous.rest_days)) != rest_days:
                changed.update(get_args(CoachExercise))
            today = _journal_local_date()
            state = RhythmState(
                rules=rules,
                rest_days=rest_days,
                started=previous.started or today,
                since={**previous.since, **{name: today for name in changed}},
            )
            if row is None:
                db.add(CoachJournalItem(
                    owner_identity_id=owner, collection="settings", item_key="rhythm",
                    document_json=state.model_dump_json(),
                ))
            else:
                row.document_json = state.model_dump_json()
            return state

    async def move_to_trash(
        self,
        operator: AuthenticatedOperator,
        collection: TrashCollection,
        item_key: str,
        *,
        discard_draft: bool = False,
    ) -> TrashItem | None:
        if collection == "goal_import_links":
            raise CoachImportConflict("coach_goal_changes_use_goals")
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

    async def list_trash(self, operator: AuthenticatedOperator, *, limit: int = 100) -> TrashSnapshot:
        async with self._operator_transaction(operator) as (db, owner):
            keys = await _trash_set(db, owner)
            visible = (await db.execute(
                select(CoachJournalItem)
                .where(*_trash_filters(owner))
                .order_by(CoachJournalItem.deleted_at.desc(), CoachJournalItem.collection, CoachJournalItem.item_key)
                .limit(min(max(limit, 1), 100)),
            )).scalars()
            items = [
                TrashItem(row.collection, _trash_document(row.collection, row.document_json), row.deleted_at, row.revision)
                for row in visible
            ]
            return TrashSnapshot(items, len(keys), _trash_set_digest(keys))

    async def restore_trash(
        self, operator: AuthenticatedOperator, collection: TrashCollection, item_key: str,
        *, revision: int, recovery_id: str | None = None,
    ) -> KeelRecord | KeelThread | None:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, collection, item_key))
            if row is None or row.deleted_at is None or row.revision != revision:
                return None
            document = _trash_document(collection, row.document_json).model_copy(update={"deleted_at": None})
            if collection == "goal_import_links":
                if row.goal_id is None or row.goal_revision is None:
                    raise CoachImportConflict("coach_goal_link_not_current")
                row.goal_id, row.goal_revision = await goal_repository.restore_coach_goal(db, operator, CoachGoalRestoreGrant(
                    owner_identity_id=owner,
                    principal_id=operator.principal.principal_id,
                    operator_session_id=operator.session_id,
                    goal_id=row.goal_id,
                    source_id=row.item_key,
                    expected_link_revision=row.revision,
                    expected_revision=row.goal_revision,
                    recovery_id=recovery_id,
                    status="completed" if document.status == "done" else "active",
                ))
            row.deleted_at = None
            row.revision += 1
            row.document_json = document.model_dump_json()
            return document

    async def keep_draft(
        self, operator: AuthenticatedOperator, item_key: str, *, expected_revision: int,
    ) -> KeelRecord | None:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, "records", item_key))
            if row is None or row.deleted_at is not None:
                return None
            document = KeelRecord.model_validate_json(row.document_json)
            if document.confirmed:
                if row.kept_from_revision == expected_revision and row.revision == expected_revision + 1:
                    return document
                raise CoachImportConflict("coach_record_revision_changed")
            if row.revision != expected_revision:
                raise CoachImportConflict("coach_record_revision_changed")
            updated = document.model_copy(update={"confirmed": 1, "updated_at": int(get_clock().time() * 1000)})
            row.kept_from_revision = expected_revision
            row.revision += 1
            row.document_json = updated.model_dump_json()
            if updated.type == "decision" and updated.status == "reviewed":
                _add_activity(db, owner, "review", updated.id)
            return updated

    async def delete_trashed(
        self, operator: AuthenticatedOperator, collection: TrashCollection, item_key: str, *, revision: int,
    ) -> bool:
        async with self._operator_transaction(operator) as (db, owner):
            row = await db.get(CoachJournalItem, (owner, collection, item_key))
            if row is None or row.deleted_at is None or row.revision != revision:
                return False
            await _remove_trashed_item(db, row)
            _audit_trash_deletion(db, operator, 1)
            return True

    async def empty_trash(self, operator: AuthenticatedOperator, *, expected_digest: str) -> int:
        async with self._operator_transaction(operator) as (db, owner):
            keys = await _trash_set(db, owner)
            if _trash_set_digest(keys) != expected_digest:
                raise CoachImportConflict("coach_trash_set_changed")
            rows = await _rows_for_purge(db, *_trash_filters(owner))
            for row in rows:
                await _remove_trashed_item(db, row)
            if rows:
                _audit_trash_deletion(db, operator, len(rows))
            return len(rows)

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
        tick = current_tick()
        if tick is None or tick.domain != SCHEDULER_DOMAIN:
            raise LifecycleBlocked("coach_retention_scheduler_tick_required")
        async with get_session() as db:
            await db.execute(text("BEGIN IMMEDIATE"))
            activation = await require_current(db)
            await assert_tick_fence(db)
            owners = (await db.execute(
                select(CoachJournalItem.owner_identity_id)
                .join(OperatorIdentity, OperatorIdentity.id == CoachJournalItem.owner_identity_id)
                .where(CoachJournalItem.collection.in_(_TRASH_COLLECTIONS),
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
                rows = await _rows_for_purge(
                    db, *_trash_filters(owner), CoachJournalItem.deleted_at <= now_ms - days * DAY_MS, limit=100,
                )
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
            await assert_tick_fence(db)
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



def _trash_filters(owner: str):
    return (
        CoachJournalItem.owner_identity_id == owner,
        CoachJournalItem.collection.in_(_TRASH_COLLECTIONS),
        CoachJournalItem.deleted_at.is_not(None),
    )


async def _trash_set(db: AsyncSession, owner: str) -> list[tuple[str, str, int]]:
    rows = (await db.execute(
        select(CoachJournalItem.collection, CoachJournalItem.item_key, CoachJournalItem.revision)
        .where(*_trash_filters(owner))
        .order_by(CoachJournalItem.collection, CoachJournalItem.item_key)
    )).all()
    return [(collection, item_key, revision) for collection, item_key, revision in rows]


async def _rows_for_purge(db: AsyncSession, *conditions, limit: int | None = None) -> list[CoachJournalItem]:
    query = select(CoachJournalItem).where(*conditions).options(load_only(
        CoachJournalItem.owner_identity_id, CoachJournalItem.collection, CoachJournalItem.item_key,
    )).order_by(CoachJournalItem.deleted_at, CoachJournalItem.collection, CoachJournalItem.item_key)
    if limit is not None:
        query = query.limit(limit)
    return list((await db.execute(query)).scalars())


def _trash_set_digest(identities: list[tuple[str, str, int]]) -> str:
    return hashlib.sha256(json.dumps(identities, separators=(",", ":")).encode()).hexdigest()


def _audit_trash_deletion(db: AsyncSession, operator: AuthenticatedOperator, count: int) -> None:
    db.add(AuditEvent(
        actor=operator.principal.principal_id, event_type="coach_trash_deleted",
        summary="Permanently removed Coach Trash entries",
        details_json=json.dumps({"count": count}),
    ))


def _trash_document(collection: TrashCollection, raw: str) -> KeelRecord | KeelThread:
    model = KeelThread if collection == "threads" else KeelRecord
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
    if row.collection == "threads":
        await db.execute(delete(CoachJournalItem).where(
            CoachJournalItem.owner_identity_id == row.owner_identity_id,
            (
                (CoachJournalItem.collection == "conversation_proposals")
                & (func.json_extract(CoachJournalItem.document_json, "$.binding.thread_id") == row.item_key)
            ) | (
                (CoachJournalItem.collection == "conversation_turns")
                & (func.json_extract(CoachJournalItem.document_json, "$.result.thread_id") == row.item_key)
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



def _message_key(thread_id: str, message_id: str) -> str:
    return canonical_digest({"thread_id": thread_id, "message_id": message_id})


async def _saved_turn_evidence(
    db: AsyncSession, owner: str, thread: KeelThread,
) -> dict[str, TurnWorkEvidence]:
    if "coach-work-evidence" not in thread.messages:
        return {}
    try:
        messages = _thread_messages(thread)
    except CoachImportConflict:
        # Keep imported transcripts readable as originally captured.
        return {}
    turns = {}
    for message in messages:
        identity, parts = message.get("id"), message.get("parts")
        if message.get("role") != "assistant" or not isinstance(identity, str) or not identity.startswith("reply-"):
            continue
        if not isinstance(parts, list) or not any(
            isinstance(part, dict) and part.get("type") == "coach-work-evidence" for part in parts
        ):
            continue
        turns[_message_key(thread.id, identity.removeprefix("reply-"))] = identity
    evidence = {}
    keys = list(turns)
    for position in range(0, len(keys), 256):
        rows = (await db.execute(select(CoachJournalItem.item_key, CoachJournalItem.document_json).where(
            CoachJournalItem.owner_identity_id == owner,
            CoachJournalItem.collection == "conversation_turns",
            CoachJournalItem.item_key.in_(keys[position:position + 256]),
            CoachJournalItem.deleted_at.is_(None),
        ))).all()
        for key, document in rows:
            result = StoredCoachTurn.model_validate_json(document).result
            if (result.thread_id == thread.id and f"reply-{result.message_id}" == turns[key]
                    and result.work_evidence is not None):
                evidence[turns[key]] = result.work_evidence
    return evidence


async def _turn_replay(db: AsyncSession, owner: str, request: CoachTurnInput) -> CoachTurnResult | None:
    row = await db.get(CoachJournalItem, (owner, "conversation_turns", _message_key(request.thread_id, request.message_id)))
    if row is None:
        return None
    thread = await db.get(CoachJournalItem, (owner, "threads", request.thread_id))
    if row.deleted_at is not None or thread is None or thread.deleted_at is not None:
        raise CoachImportConflict("coach_turn_no_longer_current")
    stored = StoredCoachTurn.model_validate_json(row.document_json)
    if stored.request_digest != canonical_digest(request.model_dump(mode="json")):
        raise CoachImportConflict("coach_turn_message_id_conflict")
    return stored.result


async def _current_turn_thread(db: AsyncSession, owner: str, request: CoachTurnInput) -> CoachJournalItem | None:
    row = await db.get(CoachJournalItem, (owner, "threads", request.thread_id))
    current = 0 if row is None else row.revision
    if current != request.expected_revision or (row is not None and row.deleted_at is not None):
        raise CoachImportConflict("coach_thread_revision_changed")
    return row



async def _opening_record(db: AsyncSession, owner: str, request: CoachTurnInput) -> KeelRecord | None:
    if request.about_record_id is None:
        return None
    row = await db.get(CoachJournalItem, (owner, "records", request.about_record_id))
    if row is None or row.deleted_at is not None or row.revision != request.about_record_revision:
        raise CoachImportConflict("coach_about_record_changed")
    return KeelRecord.model_validate_json(row.document_json)


async def _project_confirmed_records(db: AsyncSession, owner: str, thread: KeelThread) -> KeelThread:
    proposal = aliased(CoachJournalItem)
    record = aliased(CoachJournalItem)
    links = (await db.execute(
        select(func.json_extract(proposal.document_json, "$.binding.message_id"), record.item_key)
        .select_from(proposal)
        .join(record, (
            (record.owner_identity_id == proposal.owner_identity_id)
            & (record.collection == "records")
            & (record.item_key == func.json_extract(proposal.document_json, "$.record_id"))
            & (record.deleted_at.is_(None))
        ))
        .where(proposal.owner_identity_id == owner, proposal.collection == "conversation_proposals",
               proposal.deleted_at.is_(None), func.json_extract(proposal.document_json, "$.binding.thread_id") == thread.id)
    )).all()
    if not links:
        return thread
    by_message = {f"reply-{message_id}": record_id for message_id, record_id in links}
    messages = _thread_messages(thread)
    for message in messages:
        identity, parts = message.get("id"), message.get("parts")
        if isinstance(identity, str) and identity in by_message and isinstance(parts, list):
            parts.append({"type": "coach-record", "record_id": by_message[identity]})
    return thread.model_copy(update={"messages": json.dumps(messages, ensure_ascii=False, separators=(",", ":"))})

def _thread_mode(thread: KeelThread | None) -> CoachMode | None:
    try:
        return CoachMode(thread.mode) if thread is not None and thread.mode else None
    except ValueError:
        return None


def _thread_messages(thread: KeelThread | None) -> list[dict]:
    if thread is None:
        return []
    if len(thread.messages.encode()) > 1_048_576:
        raise CoachImportConflict("coach_conversation_full")
    try:
        messages = json.loads(thread.messages)
    except (ValueError, RecursionError):
        raise CoachImportConflict("coach_conversation_invalid") from None
    if not isinstance(messages, list) or any(not isinstance(message, dict) for message in messages):
        raise CoachImportConflict("coach_conversation_invalid")
    return messages


def _thread_context(thread: KeelThread | None) -> tuple[CoachMessage, ...]:
    messages = []
    remaining = 48_000
    for message in reversed(_thread_messages(thread)[-40:]):
        role = message.get("role")
        parts = message.get("parts")
        if role not in ("user", "assistant") or not isinstance(parts, list):
            continue
        content = "\n".join(
            part["text"] for part in parts
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        ).strip()
        if content:
            if len(content) > remaining:
                break
            messages.append(CoachMessage(role, content))
            remaining -= len(content)
    return tuple(reversed(messages))


def _insert_record(
    db: AsyncSession, owner: str, request: RecordInput, *, thread_id: str | None = None,
) -> RecordView:
    now = int(get_clock().time() * 1000)
    record = KeelRecord(
        id=f"coach_{uuid4().hex}", type=request.type, title=request.title, status=request.status,
        data=_record_data(request), confirmed=0 if request.type in {"principle", "decision", "self_image"} else 1,
        thread_id=thread_id, due_at=request.due_at, created_at=now, updated_at=now,
    )
    row = CoachJournalItem(
        owner_identity_id=owner, collection="records", item_key=record.id, document_json=record.model_dump_json(),
    )
    db.add(row)
    if record.type == "win":
        _add_activity(db, owner, "win", record.id)
    return RecordView(record, row.revision)

def _record_data(request: RecordInput) -> str:
    try:
        return json.dumps(request.data, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    except (ValueError, RecursionError):
        raise CoachImportConflict("coach_record_data_invalid") from None


async def _require_kept_record(db: AsyncSession, owner: str, record_id: str, kinds: set[str]) -> None:
    row = await db.get(CoachJournalItem, (owner, "records", record_id))
    if row is None or row.deleted_at is not None:
        raise CoachImportConflict("coach_record_not_current")
    record = KeelRecord.model_validate_json(row.document_json)
    if not record.confirmed or record.type not in kinds:
        raise CoachImportConflict("coach_record_not_eligible")


def _add_activity(
    db: AsyncSession, owner: str, exercise: str, record_id: str | None = None, *, local_at: datetime | None = None,
) -> KeelActivity:
    now = local_at if local_at is not None else get_clock().now(_journal_zone())
    assignment = activity_day(exercise, now)
    activity = KeelActivity(
        id=f"coach_{uuid4().hex}", exercise=exercise, day=assignment.isoformat(),
        at=int(now.timestamp() * 1000), record_id=record_id, thread_id=None,
    )
    db.add(CoachJournalItem(
        owner_identity_id=owner, collection="activity", item_key=activity.id,
        document_json=activity.model_dump_json(),
    ))
    return activity


def _normalized_rhythm_rules(rules: dict[CoachExercise, RhythmRule]) -> dict[CoachExercise, RhythmRule]:
    return {
        name: RhythmRule(per="day") if rule.per == "week" and rule.times == 7 else rule
        for name, rule in rules.items()
    }


def _journal_local_date() -> date:
    return get_clock().now(_journal_zone()).date()


def _journal_zone() -> ZoneInfo:
    try:
        return ZoneInfo(settings.user_timezone)
    except (ValueError, ZoneInfoNotFoundError):
        return ZoneInfo("UTC")


async def _current_rhythm(db: AsyncSession, owner: str, current: CoachJournalItem | None) -> RhythmState:
    from src.coach.keel_import import KeelSetting

    if current is not None:
        return RhythmState.model_validate_json(current.document_json)
    defaults = {
        "morning": RhythmRule(per="day"), "evening": RhythmRule(per="day"), "quiet_room": RhythmRule(per="day"),
        "rehearse": RhythmRule(per="week", times=3), "weekly": RhythmRule(per="week", times=1),
        "acted_as": RhythmRule(per="day"),
    }
    projected = {"rules": {name: rule.model_dump() for name, rule in defaults.items()}, "rest_days": ()}
    for source, field in (
        ("rhythm", "rules"), ("rest_days", "rest_days"), ("rhythm_since", "since"), ("rhythm_started", "started"),
    ):
        row = await db.get(CoachJournalItem, (owner, "kv", source))
        if row is None:
            continue
        try:
            raw = KeelSetting.model_validate_json(row.document_json).value
            stored = raw if field == "started" else json.loads(raw)
            if field == "rules" and isinstance(stored, dict):
                stored = {**projected["rules"], **stored}
            candidate = {**projected, field: stored}
            RhythmState.model_validate(candidate)
        except (ValueError, RecursionError):
            # Retain exact old source data under its original key. An odd
            # setting cannot corrupt the rest of the configured rhythm.
            continue
        projected = candidate
    state = RhythmState.model_validate(projected)
    return state.model_copy(update={"rules": _normalized_rhythm_rules(state.rules)})

"""Sourced entity facts: propose, review, read (#1313 slice 1).

Facts are never written silently. The only writer of ``memory_facts`` is
``apply_fact_review_in_session``, run for an operator review of one exact
proposal revision and preview. The in-session cores take the caller's open
writer, mirroring the Cordis memory methods (``memory.propose`` returns
``{proposal_ref, revision, state}``; ``memory.applyReviewed`` returns
``{record_ref, receipt_ref}``). When #1064 binds those methods, its memory
mutation service routes an ``entity_fact`` candidate to these same cores, so
fact writes move to Cordis with every other memory mutation.

Enabled sources: operator statements (slice 1) and conversation messages
(slice 2a). A message source must belong to the same operator identity and
its excerpt must be a verbatim part of the message. Deleting the
conversation removes its source rows, scrubs copied text from proposals,
withdraws pending proposals and retracts facts left without evidence, in the
deleting transaction (``remove_conversation_sources_in_session``). Memory and
connector sources wait for their own cascades.

No model call, no embedding, no TTL and no cost limit is involved.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
from types import MappingProxyType
from typing import Any
import unicodedata

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError

from src.db.engine import get_session
from src.db.fact_models import MemoryFact, MemoryFactProposal, MemoryFactSource
from src.db.models import AuditEvent, MemoryEntity, Message, OperatorSession
from src.utils.clock import get_clock

SCHEMA_VERSION = "entity_fact_proposal.v1"

# Closed predicate vocabulary and its cardinality. A single-valued predicate
# holds at most one active fact per entity; a new value must correct it.
PREDICATES = MappingProxyType({
    "role": "single",
    "located_in": "single",
    "works_on": "multi",
    "member_of": "multi",
    "prefers": "multi",
    "committed_to": "multi",
    "note": "multi",
})
# Every source kind the store understands; ``connector_item`` waits for #1310.
SOURCE_KINDS = frozenset({"operator", "conversation_message", "memory", "connector_item"})
# Kinds a proposal may cite today. Others need the deletion cascade first.
ENABLED_SOURCE_KINDS = frozenset({"operator", "conversation_message"})
VALUE_MAX = 500
EXCERPT_MAX = 1000
PAGE_MAX = 50
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


class FactReviewError(ValueError):
    """A typed refusal; ``code`` is the operator-visible reason."""

    def __init__(self, code: str, status_code: int = 409):
        super().__init__(code)
        self.code = code
        self.status_code = status_code


@dataclass(frozen=True)
class FactCandidate:
    entity_id: str
    predicate: str
    value_text: str
    source_kind: str
    source_ref: str
    object_entity_id: str | None = None
    source_excerpt: str | None = None
    extractor: str = "operator"
    corrects_fact_id: str | None = None


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def normalize_value(value: str) -> str:
    """Display form: NFC, whitespace collapsed, trimmed."""
    return " ".join(unicodedata.normalize("NFC", str(value or "")).split())


def value_key(value: str) -> str:
    """Comparison form: the display form, casefolded."""
    return normalize_value(value).casefold()


def claim_key(owner_identity_id: str, entity_id: str, predicate: str, value: str,
              object_entity_id: str | None) -> str:
    return _digest({"schema": SCHEMA_VERSION, "owner": owner_identity_id, "entity": entity_id,
                    "predicate": predicate, "value": value_key(value), "object": object_entity_id})


def request_key(owner_identity_id: str, claim: str, source_kind: str, source_ref: str) -> str:
    return _digest({"schema": SCHEMA_VERSION, "owner": owner_identity_id, "claim": claim,
                    "source_kind": source_kind, "source_ref": source_ref})


def source_set_digest(sources: list[tuple[str, str, str | None]]) -> str:
    return _digest(sorted([kind, ref, _digest(excerpt)] for kind, ref, excerpt in sources))


def preview_digest(row: MemoryFactProposal) -> str:
    """Binds a review to what the operator saw: revision, claim and source."""
    return _digest({
        "proposal": row.proposal_id, "revision": row.revision, "entity": row.entity_id,
        "object": row.object_entity_id, "predicate": row.predicate, "value": row.value_text,
        "corrects": row.corrects_fact_id,
        "sources": source_set_digest([(row.source_kind, row.source_ref, row.source_excerpt)]),
    })


def _encode_cursor(values: list[str]) -> str:
    return base64.urlsafe_b64encode(_canonical(values).encode("utf-8")).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None, size: int) -> list[str] | None:
    if cursor is None:
        return None
    try:
        values = json.loads(base64.urlsafe_b64decode((cursor + "=" * (-len(cursor) % 4)).encode("ascii")))
    except (ValueError, UnicodeError) as exc:
        raise FactReviewError("fact_cursor_invalid", 400) from exc
    if type(values) is not list or len(values) != size or not all(type(value) is str for value in values):
        raise FactReviewError("fact_cursor_invalid", 400)
    return values


def _cursor_time(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise FactReviewError("fact_cursor_invalid", 400) from exc


def _page_limit(limit: int) -> int:
    if type(limit) is not int or not 1 <= limit <= PAGE_MAX:
        raise FactReviewError("fact_page_limit_invalid", 422)
    return limit


def _identifier(value: str | None, code: str) -> str:
    text = str(value or "")
    if not _IDENTIFIER.fullmatch(text):
        raise FactReviewError(code, 422)
    return text


def _audit(db, *, actor: str, event_type: str, summary: str, details: dict[str, Any]) -> str:
    """Ids and reason codes only; never fact text or source text."""
    event = AuditEvent(actor=actor, event_type=event_type, tool_name="memory.facts", risk_level="low",
                       policy_mode="operator_review", summary=summary, details_json=_canonical(details),
                       created_at=get_clock().now(timezone.utc))
    db.add(event)
    return event.id


async def _message_owner(db, message: Message) -> str | None:
    if not message.operator_session_id:
        return None
    root = await db.get(OperatorSession, message.operator_session_id)
    return root.operator_identity_id if root is not None else None


async def _check_source(db, owner_identity_id: str, source_kind: str, source_ref: str,
                        excerpt: str | None) -> None:
    """A cited source must exist, belong to this owner, and contain its excerpt verbatim."""
    if source_kind == "operator":
        return
    if source_kind != "conversation_message":
        raise FactReviewError("fact_source_kind_not_enabled", 422)
    if excerpt is None:
        raise FactReviewError("fact_source_excerpt_invalid", 422)
    message = await db.get(Message, source_ref)
    # Another owner's message and a missing one answer the same, with no existence hint.
    if message is None or await _message_owner(db, message) != owner_identity_id:
        raise FactReviewError("fact_source_unavailable", 404)
    if value_key(excerpt) not in value_key(message.content):
        raise FactReviewError("fact_source_excerpt_mismatch", 422)


async def _entity(db, entity_id: str | None, code: str = "fact_entity_unavailable") -> MemoryEntity:
    entity = await db.get(MemoryEntity, entity_id) if entity_id else None
    if entity is None:
        raise FactReviewError(code, 404)
    return entity


async def _active_fact(db, owner: str, fact_id: str | None) -> MemoryFact | None:
    if not fact_id:
        return None
    fact = await db.get(MemoryFact, fact_id)
    if fact is None or fact.owner_identity_id != owner or fact.status != "active":
        return None
    return fact


def proposal_projection(row: MemoryFactProposal, *, replayed: bool = False) -> dict[str, Any]:
    return {
        "proposal_ref": row.proposal_id,
        "revision": row.revision,
        "state": row.status,
        "entity_id": row.entity_id,
        "object_entity_id": row.object_entity_id,
        "predicate": row.predicate,
        "cardinality": PREDICATES.get(row.predicate),
        "value_text": row.value_text,
        "source": {"source_kind": row.source_kind, "source_ref": row.source_ref,
                   "source_excerpt": row.source_excerpt},
        "extractor": row.extractor,
        "corrects_fact_id": row.corrects_fact_id,
        "operator_edited": row.operator_edited,
        "preview_digest": row.preview_digest,
        "accepted_fact_id": row.accepted_fact_id,
        "memory_status": "proposal_only",
        "replayed": replayed,
    }


async def propose_fact_in_session(db, owner_identity_id: str, actor: str,
                                  candidate: FactCandidate) -> dict[str, Any]:
    """Create or replay one proposal. Writes no fact."""
    if candidate.predicate not in PREDICATES:
        raise FactReviewError("fact_predicate_unknown", 422)
    if candidate.source_kind not in SOURCE_KINDS:
        raise FactReviewError("fact_source_kind_unknown", 422)
    if candidate.source_kind not in ENABLED_SOURCE_KINDS:
        raise FactReviewError("fact_source_kind_not_enabled", 422)
    source_ref = _identifier(candidate.source_ref, "fact_source_ref_invalid")
    extractor = _identifier(candidate.extractor, "fact_extractor_invalid")
    value = normalize_value(candidate.value_text)
    if not value or len(value) > VALUE_MAX:
        raise FactReviewError("fact_value_invalid", 422)
    excerpt = None if candidate.source_excerpt is None else normalize_value(candidate.source_excerpt)
    if candidate.source_kind == "operator" and excerpt is not None:
        # The operator's statement is the value itself; nothing is copied.
        raise FactReviewError("fact_source_excerpt_invalid", 422)
    if excerpt is not None and (not excerpt or len(excerpt) > EXCERPT_MAX):
        raise FactReviewError("fact_source_excerpt_invalid", 422)
    await _check_source(db, owner_identity_id, candidate.source_kind, source_ref, excerpt)
    await _entity(db, candidate.entity_id)
    if candidate.object_entity_id is not None:
        if candidate.object_entity_id == candidate.entity_id:
            raise FactReviewError("fact_object_entity_invalid", 422)
        await _entity(db, candidate.object_entity_id, "fact_object_entity_unavailable")
    if candidate.corrects_fact_id is not None:
        target = await _active_fact(db, owner_identity_id, candidate.corrects_fact_id)
        if target is None or target.entity_id != candidate.entity_id or target.predicate != candidate.predicate:
            raise FactReviewError("fact_correction_target_unavailable", 404)

    claim = claim_key(owner_identity_id, candidate.entity_id, candidate.predicate, value,
                      candidate.object_entity_id)
    request = request_key(owner_identity_id, claim, candidate.source_kind, source_ref)
    existing = await db.scalar(select(MemoryFactProposal).where(
        MemoryFactProposal.owner_identity_id == owner_identity_id,
        MemoryFactProposal.request_idempotency_key == request))
    if existing is not None:
        if existing.corrects_fact_id != candidate.corrects_fact_id:
            raise FactReviewError("fact_request_conflict")
        return proposal_projection(existing, replayed=True)
    pending = await db.scalar(select(MemoryFactProposal).where(
        MemoryFactProposal.owner_identity_id == owner_identity_id,
        MemoryFactProposal.claim_key == claim, MemoryFactProposal.status == "proposed"))
    if pending is not None:
        if pending.corrects_fact_id != candidate.corrects_fact_id:
            # Replaying would silently drop (or add) a correction target.
            raise FactReviewError("fact_claim_pending")
        # The same claim is already waiting for review: one claim, one review.
        return proposal_projection(pending, replayed=True)
    active = await db.scalar(select(MemoryFact.fact_id).where(
        MemoryFact.owner_identity_id == owner_identity_id, MemoryFact.claim_key == claim,
        MemoryFact.status == "active"))
    if active is not None:
        raise FactReviewError("fact_claim_already_active")

    now = get_clock().now(timezone.utc)
    row = MemoryFactProposal(
        schema_version=SCHEMA_VERSION, owner_identity_id=owner_identity_id, entity_id=candidate.entity_id,
        object_entity_id=candidate.object_entity_id, predicate=candidate.predicate, value_text=value,
        claim_key=claim, original_claim_key=claim, request_idempotency_key=request,
        source_kind=candidate.source_kind, source_ref=source_ref, source_excerpt=excerpt, extractor=extractor,
        corrects_fact_id=candidate.corrects_fact_id, preview_digest="", status="proposed", revision=1,
        created_at=now, updated_at=now)
    row.preview_digest = preview_digest(row)
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise FactReviewError("fact_proposal_conflict") from exc
    _audit(db, actor=actor, event_type="memory_fact_proposed", summary="Fact proposed for review",
           details={"proposal_id": row.proposal_id, "entity_id": row.entity_id, "predicate": row.predicate,
                    "source_kind": row.source_kind, "extractor": row.extractor})
    return proposal_projection(row)


async def _owned_proposal(db, owner_identity_id: str, proposal_id: str) -> MemoryFactProposal:
    row = await db.get(MemoryFactProposal, proposal_id)
    if row is None or row.owner_identity_id != owner_identity_id:
        # No existence hint for another owner's proposal.
        raise FactReviewError("fact_proposal_not_found", 404)
    return row


def _bound(row: MemoryFactProposal, expected_revision: int, expected_preview_digest: str) -> None:
    if row.revision != expected_revision or row.preview_digest != expected_preview_digest:
        raise FactReviewError("fact_proposal_changed")


async def revise_fact_proposal_in_session(db, owner_identity_id: str, actor: str, proposal_id: str, *,
                                          expected_revision: int, expected_preview_digest: str,
                                          value_text: str) -> dict[str, Any]:
    """Stage the operator's edited value as the next revision; accept it separately."""
    row = await _owned_proposal(db, owner_identity_id, proposal_id)
    if row.status != "proposed":
        raise FactReviewError("fact_proposal_not_pending")
    _bound(row, expected_revision, expected_preview_digest)
    value = normalize_value(value_text)
    if not value or len(value) > VALUE_MAX:
        raise FactReviewError("fact_value_invalid", 422)
    claim = claim_key(owner_identity_id, row.entity_id, row.predicate, value, row.object_entity_id)
    if claim != row.claim_key:
        clash = await db.scalar(select(MemoryFactProposal.proposal_id).where(
            MemoryFactProposal.owner_identity_id == owner_identity_id, MemoryFactProposal.claim_key == claim,
            MemoryFactProposal.status == "proposed"))
        if clash is not None:
            raise FactReviewError("fact_claim_pending")
    row.value_text = value
    row.claim_key = claim
    row.operator_edited = True
    row.revision += 1
    row.updated_at = get_clock().now(timezone.utc)
    row.preview_digest = preview_digest(row)
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise FactReviewError("fact_claim_pending") from exc
    _audit(db, actor=actor, event_type="memory_fact_proposal_revised", summary="Fact proposal edited",
           details={"proposal_id": row.proposal_id, "revision": row.revision})
    return proposal_projection(row)


async def apply_fact_review_in_session(db, owner_identity_id: str, actor: str, proposal_id: str, *,
                                       action: str, expected_revision: int,
                                       expected_preview_digest: str) -> dict[str, Any]:
    """The only writer of ``memory_facts``: accept or reject one exact proposal revision."""
    if action not in {"accept", "reject"}:
        raise FactReviewError("fact_review_action_unknown", 422)
    row = await _owned_proposal(db, owner_identity_id, proposal_id)
    done = {"accept": "accepted", "reject": "rejected"}[action]
    if row.status == done and row.revision == expected_revision and row.preview_digest == expected_preview_digest:
        return _review_result(row, receipt_ref=None, replayed=True)
    if row.status != "proposed":
        raise FactReviewError("fact_proposal_not_pending")
    _bound(row, expected_revision, expected_preview_digest)
    now = get_clock().now(timezone.utc)
    if action == "reject":
        row.status = "rejected"
        row.reviewed_by_principal_id = actor
        row.reviewed_at = row.updated_at = now
        db.add(row)
        receipt = _audit(db, actor=actor, event_type="memory_fact_rejected", summary="Fact proposal rejected",
                         details={"proposal_id": row.proposal_id, "revision": row.revision})
        await db.flush()
        return _review_result(row, receipt_ref=receipt)

    await _entity(db, row.entity_id)
    if row.object_entity_id is not None:
        await _entity(db, row.object_entity_id, "fact_object_entity_unavailable")
    await _check_source(db, owner_identity_id, row.source_kind, row.source_ref, row.source_excerpt)
    target = None
    if row.corrects_fact_id is not None:
        target = await _active_fact(db, owner_identity_id, row.corrects_fact_id)
        if target is None or target.entity_id != row.entity_id or target.predicate != row.predicate:
            raise FactReviewError("fact_correction_target_unavailable", 404)
    if await db.scalar(select(MemoryFact.fact_id).where(
            MemoryFact.owner_identity_id == owner_identity_id, MemoryFact.claim_key == row.claim_key,
            MemoryFact.status == "active")) is not None:
        raise FactReviewError("fact_claim_already_active")
    if PREDICATES[row.predicate] == "single":
        others = (await db.scalars(select(MemoryFact.fact_id).where(
            MemoryFact.owner_identity_id == owner_identity_id, MemoryFact.entity_id == row.entity_id,
            MemoryFact.predicate == row.predicate, MemoryFact.status == "active"))).all()
        if set(others) - ({target.fact_id} if target is not None else set()):
            # A single-valued predicate changes only through an explicit correction.
            raise FactReviewError("fact_conflicts_with_active")
    fact = MemoryFact(owner_identity_id=owner_identity_id, entity_id=row.entity_id,
                      object_entity_id=row.object_entity_id, predicate=row.predicate, value_text=row.value_text,
                      claim_key=row.claim_key, status="active", origin_proposal_id=row.proposal_id,
                      operator_edited=row.operator_edited or row.source_kind == "operator",
                      created_at=now, updated_at=now)
    if target is not None:
        target.status = "superseded"
        target.superseded_by_fact_id = fact.fact_id
        target.revision += 1
        target.updated_at = now
        db.add(target)
        # Retire the old row before the new active row takes the claim slot.
        await db.flush()
    db.add(fact)
    # Insert the fact before its source row by construction, not by mapper order.
    await db.flush()
    db.add(MemoryFactSource(fact_id=fact.fact_id, owner_identity_id=owner_identity_id,
                            source_kind=row.source_kind, source_ref=row.source_ref,
                            source_excerpt=row.source_excerpt, proposal_id=row.proposal_id,
                            added_by="operator_review", created_at=now))
    row.status = "accepted"
    row.accepted_fact_id = fact.fact_id
    row.reviewed_by_principal_id = actor
    row.reviewed_at = row.updated_at = now
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        raise FactReviewError("fact_claim_already_active") from exc
    receipt = _audit(db, actor=actor, event_type="memory_fact_accepted", summary="Fact accepted",
                     details={"proposal_id": row.proposal_id, "revision": row.revision, "fact_id": fact.fact_id,
                              "superseded_fact_id": target.fact_id if target is not None else None})
    await db.flush()
    return _review_result(row, receipt_ref=receipt)


def _review_result(row: MemoryFactProposal, *, receipt_ref: str | None, replayed: bool = False) -> dict[str, Any]:
    accepted = row.status == "accepted"
    return {
        "proposal_ref": row.proposal_id,
        "revision": row.revision,
        "state": row.status,
        "record_ref": row.accepted_fact_id if accepted else None,
        "receipt_ref": receipt_ref,
        "memory_status": "reviewed_update" if accepted else "no_learning",
        "replayed": replayed,
    }


async def _owner(db, operator) -> str:
    """The stable operator identity, proven in this session (Coach pattern)."""
    from src.auth.ownership import require_current_operator_identity
    from src.auth.service import AuthFailure
    from src.security.trust_contract import AuthorityGrant, PrincipalType

    principal = getattr(operator, "principal", None)
    if (principal is None or principal.principal_type is not PrincipalType.OPERATOR or not principal.authenticated
            or principal.revoked or AuthorityGrant.CAPABILITY_EXECUTE not in principal.grants):
        raise FactReviewError("fact_operator_required", 403)
    try:
        identity = await require_current_operator_identity(db, operator)
    except AuthFailure as exc:
        if exc.code == "ownership_proof_required":
            raise FactReviewError("ownership_proof_required", 403) from exc
        # A revoked or expired session is an authentication failure, as on the rest of the memory router.
        raise FactReviewError("authentication_required", 401) from exc
    return identity.id


async def _writer(db) -> None:
    from src.work_board.repository import _begin_sqlite_immediate
    await _begin_sqlite_immediate(db)


async def propose_fact(operator, candidate: FactCandidate) -> dict[str, Any]:
    async with get_session() as db:
        await _writer(db)
        owner = await _owner(db, operator)
        return await propose_fact_in_session(db, owner, operator.principal.principal_id, candidate)


async def revise_fact_proposal(operator, proposal_id: str, **kwargs) -> dict[str, Any]:
    async with get_session() as db:
        await _writer(db)
        owner = await _owner(db, operator)
        return await revise_fact_proposal_in_session(db, owner, operator.principal.principal_id, proposal_id,
                                                     **kwargs)


async def review_fact_proposal(operator, proposal_id: str, **kwargs) -> dict[str, Any]:
    async with get_session() as db:
        await _writer(db)
        owner = await _owner(db, operator)
        return await apply_fact_review_in_session(db, owner, operator.principal.principal_id, proposal_id,
                                                  **kwargs)


async def list_fact_proposals(operator, *, entity_id: str | None = None, status: str = "proposed",
                              limit: int = PAGE_MAX, cursor: str | None = None) -> dict[str, Any]:
    """Oldest first, keyset-paged on (created_at, proposal_id)."""
    limit = _page_limit(limit)
    after = _decode_cursor(cursor, 2)
    async with get_session() as db:
        owner = await _owner(db, operator)
        statement = select(MemoryFactProposal).where(MemoryFactProposal.owner_identity_id == owner,
                                                      MemoryFactProposal.status == status)
        if entity_id is not None:
            statement = statement.where(MemoryFactProposal.entity_id == entity_id)
        if after is not None:
            created = _cursor_time(after[0])
            statement = statement.where(or_(
                MemoryFactProposal.created_at > created,
                and_(MemoryFactProposal.created_at == created, MemoryFactProposal.proposal_id > after[1])))
        rows = (await db.scalars(statement.order_by(MemoryFactProposal.created_at,
                                                    MemoryFactProposal.proposal_id).limit(limit + 1))).all()
        page = rows[:limit]
        next_cursor = (_encode_cursor([page[-1].created_at.isoformat(), page[-1].proposal_id])
                       if len(rows) > limit else None)
        return {"proposals": [proposal_projection(row) for row in page], "next_cursor": next_cursor}


async def read_entity_facts(operator, entity_id: str, *, include_history: bool = False,
                            limit: int = PAGE_MAX, cursor: str | None = None) -> dict[str, Any]:
    """One entity's facts, each with every source. 404 unless the reader has a fact or proposal on it.

    Keyset-paged on (predicate, created_at, fact_id).
    """
    limit = _page_limit(limit)
    after = _decode_cursor(cursor, 3)
    async with get_session() as db:
        owner = await _owner(db, operator)
        entity = await db.get(MemoryEntity, entity_id)
        anchored = entity is not None and (
            await db.scalar(select(MemoryFact.fact_id).where(
                MemoryFact.owner_identity_id == owner, MemoryFact.entity_id == entity_id).limit(1)) is not None
            or await db.scalar(select(MemoryFactProposal.proposal_id).where(
                MemoryFactProposal.owner_identity_id == owner,
                MemoryFactProposal.entity_id == entity_id).limit(1)) is not None)
        if not anchored:
            # The entity table is shared; never confirm that another owner's entity exists.
            raise FactReviewError("fact_entity_unavailable", 404)
        statement = select(MemoryFact).where(MemoryFact.owner_identity_id == owner, MemoryFact.entity_id == entity_id)
        if not include_history:
            statement = statement.where(MemoryFact.status == "active")
        if after is not None:
            created = _cursor_time(after[1])
            statement = statement.where(or_(
                MemoryFact.predicate > after[0],
                and_(MemoryFact.predicate == after[0], or_(
                    MemoryFact.created_at > created,
                    and_(MemoryFact.created_at == created, MemoryFact.fact_id > after[2])))))
        rows = (await db.scalars(statement.order_by(MemoryFact.predicate, MemoryFact.created_at,
                                                    MemoryFact.fact_id).limit(limit + 1))).all()
        facts = rows[:limit]
        next_cursor = (_encode_cursor([facts[-1].predicate, facts[-1].created_at.isoformat(), facts[-1].fact_id])
                       if len(rows) > limit else None)
        sources: dict[str, list[MemoryFactSource]] = {fact.fact_id: [] for fact in facts}
        if facts:
            for source in (await db.scalars(select(MemoryFactSource).where(
                    MemoryFactSource.owner_identity_id == owner,
                    MemoryFactSource.fact_id.in_(list(sources))).order_by(
                    MemoryFactSource.created_at, MemoryFactSource.id))).all():
                sources[source.fact_id].append(source)
        return {
            # Only the type: names and aliases on the shared entity row may come from another owner.
            "entity_id": entity.id,
            "entity_type": getattr(entity.entity_type, "value", entity.entity_type),
            "facts": [{
                "fact_id": fact.fact_id,
                "predicate": fact.predicate,
                "cardinality": PREDICATES.get(fact.predicate),
                "value_text": fact.value_text,
                "object_entity_id": fact.object_entity_id,
                "status": fact.status,
                "superseded_by_fact_id": fact.superseded_by_fact_id,
                "operator_edited": fact.operator_edited,
                "revision": fact.revision,
                "origin_proposal_id": fact.origin_proposal_id,
                "sources": [{
                    "source_kind": source.source_kind,
                    "source_ref": source.source_ref,
                    "source_excerpt": source.source_excerpt,
                    "proposal_id": source.proposal_id,
                    "added_by": source.added_by,
                } for source in sources[fact.fact_id]],
            } for fact in facts],
            "next_cursor": next_cursor,
        }


async def remove_conversation_sources_in_session(db, message_ids: list[str] | tuple[str, ...]) -> dict[str, int]:
    """Removing a conversation removes what was copied from it, in the caller's transaction.

    - every fact source citing one of the messages is deleted;
    - an accepted fact left with no source is retracted, unless the operator
      edited its value, in which case the operator's review becomes its source;
    - every proposal citing one of the messages loses its excerpt; a pending
      one is withdrawn and loses its value too, and so does a rejected one.

    Facts are never re-created here; only the operator review writes a fact.
    """
    refs = sorted({str(ref) for ref in message_ids if ref})
    counts = {"sources_removed": 0, "facts_retracted": 0, "facts_kept_by_operator": 0, "proposals_withdrawn": 0}
    if not refs:
        return counts
    now = get_clock().now(timezone.utc)
    sources = (await db.scalars(select(MemoryFactSource).where(
        MemoryFactSource.source_kind == "conversation_message", MemoryFactSource.source_ref.in_(refs)))).all()
    touched = sorted({source.fact_id for source in sources})
    for source in sources:
        await db.delete(source)
    counts["sources_removed"] = len(sources)
    await db.flush()
    for fact_id in touched:
        fact = await db.get(MemoryFact, fact_id)
        remaining = await db.scalar(select(MemoryFactSource.id).where(MemoryFactSource.fact_id == fact_id).limit(1))
        if fact is None or remaining is not None:
            continue
        if fact.operator_edited:
            db.add(MemoryFactSource(fact_id=fact.fact_id, owner_identity_id=fact.owner_identity_id,
                                    source_kind="operator", source_ref=fact.origin_proposal_id, source_excerpt=None,
                                    proposal_id=fact.origin_proposal_id, added_by="operator_edit_kept",
                                    created_at=now))
            counts["facts_kept_by_operator"] += 1
            continue
        if fact.status == "active":
            fact.status = "retracted"
            fact.revision += 1
            fact.updated_at = now
            db.add(fact)
            counts["facts_retracted"] += 1
    proposals = (await db.scalars(select(MemoryFactProposal).where(
        MemoryFactProposal.source_kind == "conversation_message", MemoryFactProposal.source_ref.in_(refs)))).all()
    for proposal in proposals:
        proposal.source_excerpt = None
        if proposal.status == "proposed":
            proposal.status = "withdrawn"
            counts["proposals_withdrawn"] += 1
        if proposal.status in {"withdrawn", "rejected"}:
            # Never reviewed into a fact: the value came from the removed text.
            proposal.value_text = ""
        proposal.revision += 1
        proposal.updated_at = now
        proposal.preview_digest = preview_digest(proposal)
        db.add(proposal)
    await db.flush()
    if any(counts.values()):
        _audit(db, actor="system", event_type="memory_fact_sources_removed",
               summary="Conversation deleted: fact sources removed", details={**counts, "source_kind": "conversation_message"})
    return counts

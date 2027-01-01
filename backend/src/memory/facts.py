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
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import re
from types import MappingProxyType
from typing import Any
import unicodedata
import uuid

from sqlalchemy import and_, event as sa_event, exists, inspect as sa_inspect, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session as OrmSession
from sqlmodel import col

from src.db.engine import get_session
from src.db.fact_models import MemoryEntityAnchor, MemoryFact, MemoryFactProposal, MemoryFactSource
from src.db.models import (
    AuditEvent,
    ConnectorConnection,
    ConnectorEvidence,
    Memory,
    MemoryEntity,
    MemoryEntityType,
    MemoryStatus,
    MemoryTombstone,
    Message,
    OperatorSession,
)
from src.memory.snapshots import invalidate_bounded_guardian_snapshot_cache
from src.utils.clock import get_clock

SCHEMA_VERSION = "entity_fact_proposal.v1"
# Marks a key or digest replaced because the text it hashed was removed.
REMOVED_PREFIX = "removed:"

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
class FactSourceKind(StrEnum):
    """Canonical provenance source kinds understood by the entity fact store."""

    OPERATOR = "operator"
    CONVERSATION_MESSAGE = "conversation_message"
    MEMORY = "memory"
    CONNECTOR_ITEM = "connector_item"


# Every source kind the store understands.
SOURCE_KINDS = frozenset(kind.value for kind in FactSourceKind)
# All canonical provenance kinds are enabled with atomic deletion cascades (#1313).
ENABLED_SOURCE_KINDS = SOURCE_KINDS
VALUE_MAX = 500
EXCERPT_MAX = 1000
# A quote shorter than this says too little to be evidence.
EXCERPT_MIN = 8
PAGE_MAX = 50
MAX_EXTRACTION_CHARS = 24_576
MAX_EXTRACTION_SEGMENTS = 64
MAX_EXTRACTION_RECORDS = 100
DEFAULT_MAX_EXTRACTED_FACTS = 8
_SQLITE_IN_CHUNK = 400
_MEMORY_CASCADE_COLUMNS: frozenset[str] = frozenset({"status", "content"})
_CONNECTOR_CASCADE_COLUMNS: frozenset[str] = frozenset({"body_cipher", "purged_at"})
_FORGOTTEN_MEMORY_SENTINEL = "[forgotten by operator]"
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


async def _memory_owner(db, memory: Memory) -> str | None:
    if not memory.source_session_id:
        return None
    root = await db.get(OperatorSession, memory.source_session_id)
    return root.operator_identity_id if root is not None else None


async def _principal_belongs_to_owner(db, owner_identity_id: str, principal_id: str | None) -> bool:
    if not principal_id:
        return False
    session_id = await db.scalar(
        select(col(OperatorSession.id)).where(
            col(OperatorSession.operator_identity_id) == owner_identity_id,
            or_(
                col(OperatorSession.principal_id) == principal_id,
                col(OperatorSession.legacy_owner_principal_id) == principal_id,
            ),
        ).limit(1)
    )
    return session_id is not None


async def _decrypt_connector_evidence_in_session(db, evidence: ConnectorEvidence) -> str | None:
    """Decrypt a live connector evidence row inside the caller's DB session."""
    if evidence.body_cipher is None or evidence.purged_at is not None:
        return None
    connection = await db.get(ConnectorConnection, evidence.connection_id)
    if connection is None or connection.owner_principal_id != evidence.owner_principal_id:
        return None
    from cryptography.fernet import Fernet, InvalidToken
    from src.connectors.sdk import EVIDENCE_KEY, vault_key
    from src.vault.repository import vault_repository

    name = vault_key(connection.vault_secret_key, EVIDENCE_KEY)
    data_key = await vault_repository.read_in(db, name, owner_principal_id=evidence.owner_principal_id)
    if data_key is None:
        return None
    try:
        return Fernet(data_key.encode("utf-8")).decrypt(evidence.body_cipher.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError):
        return None


def _folded_with_offsets(text: str) -> tuple[str, list[int]]:
    """The comparison form of ``text`` and, per character, its offset in the NFC text."""
    folded: list[str] = []
    offsets: list[int] = []
    pending_space = False
    for index, char in enumerate(text):
        if char.isspace():
            pending_space = bool(folded)
            continue
        if pending_space:
            folded.append(" ")
            offsets.append(index)
            pending_space = False
        for piece in char.casefold():
            folded.append(piece)
            offsets.append(index)
    return "".join(folded), offsets


def quoted_slice(message: str, excerpt: str) -> str | None:
    """The message's own words for ``excerpt``, if it quotes whole words; else ``None``.

    Matching ignores case and spacing. The match must start and end on word
    boundaries, so a fragment of a word never counts as a quote.
    """
    nfc = unicodedata.normalize("NFC", message)
    folded, offsets = _folded_with_offsets(nfc)
    needle = value_key(excerpt)
    if not needle:
        return None
    start = folded.find(needle)
    while start >= 0:
        end = start + len(needle)
        before = folded[start - 1] if start > 0 else " "
        after = folded[end] if end < len(folded) else " "
        if not (before.isalnum() or before == "_") and not (after.isalnum() or after == "_"):
            return normalize_value(nfc[offsets[start]:offsets[end - 1] + 1])
        start = folded.find(needle, start + 1)
    return None


async def _check_source(db, owner_identity_id: str, source_kind: str, source_ref: str,
                        excerpt: str | None) -> str | None:
    """A cited source must exist, be owned by the operator, and contain its excerpt.

    Returns the excerpt verbatim from the canonical source text (the stored form).
    """
    if source_kind == FactSourceKind.OPERATOR.value:
        return None
    if source_kind not in ENABLED_SOURCE_KINDS:
        raise FactReviewError("fact_source_kind_not_enabled", 422)
    if excerpt is None or len(value_key(excerpt)) < EXCERPT_MIN:
        raise FactReviewError("fact_source_excerpt_invalid", 422)

    source_texts: list[str] = []
    if source_kind == FactSourceKind.CONVERSATION_MESSAGE.value:
        message = await db.get(Message, source_ref)
        # Missing, another owner's, and not the operator's own words (assistant, step and
        # error rows carry the operator's lineage too) all answer the same, with no hint.
        if (message is None or message.role != "user"
                or await _message_owner(db, message) != owner_identity_id):
            raise FactReviewError("fact_source_unavailable", 404)
        source_texts.append(message.content)
    elif source_kind == FactSourceKind.MEMORY.value:
        memory = await db.get(Memory, source_ref)
        tombstone = await db.scalar(
            select(col(MemoryTombstone.id)).where(col(MemoryTombstone.memory_id) == source_ref).limit(1)
        )
        if (
            memory is None
            or memory.status != MemoryStatus.active
            or tombstone is not None
            or memory.content == _FORGOTTEN_MEMORY_SENTINEL
            or await _memory_owner(db, memory) != owner_identity_id
        ):
            raise FactReviewError("fact_source_unavailable", 404)
        source_texts.append(memory.content)
        if memory.summary:
            source_texts.append(memory.summary)
    elif source_kind == FactSourceKind.CONNECTOR_ITEM.value:
        evidence = await db.get(ConnectorEvidence, source_ref)
        if (
            evidence is None
            or evidence.body_cipher is None
            or evidence.purged_at is not None
            or not await _principal_belongs_to_owner(db, owner_identity_id, evidence.owner_principal_id)
        ):
            raise FactReviewError("fact_source_unavailable", 404)
        decrypted = await _decrypt_connector_evidence_in_session(db, evidence)
        if decrypted is None:
            raise FactReviewError("fact_source_unavailable", 404)
        source_texts.append(decrypted)
    else:
        raise FactReviewError("fact_source_kind_not_enabled", 422)

    needle = value_key(excerpt)
    if not any(needle in value_key(candidate_text) for candidate_text in source_texts):
        raise FactReviewError("fact_source_excerpt_mismatch", 422)
    for candidate_text in source_texts:
        quoted = quoted_slice(candidate_text, excerpt)
        if quoted is not None:
            return quoted
    # Found only inside a word: not a quote.
    raise FactReviewError("fact_source_excerpt_invalid", 422)


async def _is_entity_anchored_for_owner(
    db: AsyncSession,
    owner_identity_id: str,
    entity_id: str,
) -> bool:
    """Return True only if ``owner_identity_id`` owns an anchor, fact, or proposal on ``entity_id``."""
    if (
        await db.scalar(
            select(col(MemoryEntityAnchor.id))
            .where(
                col(MemoryEntityAnchor.owner_identity_id) == owner_identity_id,
                col(MemoryEntityAnchor.entity_id) == entity_id,
            )
            .limit(1)
        )
        is not None
    ):
        return True
    if (
        await db.scalar(
            select(col(MemoryFact.fact_id))
            .where(
                col(MemoryFact.owner_identity_id) == owner_identity_id,
                or_(
                    col(MemoryFact.entity_id) == entity_id,
                    col(MemoryFact.object_entity_id) == entity_id,
                ),
            )
            .limit(1)
        )
        is not None
    ):
        return True
    return (
        await db.scalar(
            select(col(MemoryFactProposal.proposal_id))
            .where(
                col(MemoryFactProposal.owner_identity_id) == owner_identity_id,
                or_(
                    col(MemoryFactProposal.entity_id) == entity_id,
                    col(MemoryFactProposal.object_entity_id) == entity_id,
                ),
            )
            .limit(1)
        )
        is not None
    )


async def _entity_for_owner(
    db: AsyncSession,
    owner_identity_id: str,
    entity_id: str | None,
    code: str = "fact_entity_unavailable",
) -> MemoryEntity:
    """Resolve an entity strictly anchored to ``owner_identity_id``; identical 404 otherwise."""
    entity = await db.get(MemoryEntity, entity_id) if entity_id else None
    if entity is None or not await _is_entity_anchored_for_owner(db, owner_identity_id, entity.id):
        # The entity table is shared; never confirm that an unowned or foreign entity exists.
        raise FactReviewError(code, 404)
    return entity


_ENTITY_NAME_MAX = 160
OWNER_ENTITY_KEY_PREFIX = "owner:"


def _owner_scoped_entity_key(
    owner_identity_id: str,
    entity_type: MemoryEntityType,
    display_name: str,
) -> str:
    owner_tag = hashlib.sha256(f"entity-anchor:{owner_identity_id}".encode("utf-8")).hexdigest()
    claim_part = hashlib.sha256(f"{entity_type.value}:{value_key(display_name)}".encode("utf-8")).hexdigest()
    return f"{OWNER_ENTITY_KEY_PREFIX}{owner_tag}:{claim_part}"


def _coerce_entity_type(entity_type: MemoryEntityType | str) -> MemoryEntityType:
    if isinstance(entity_type, MemoryEntityType):
        return entity_type
    try:
        return MemoryEntityType(str(entity_type or "").strip().lower())
    except ValueError as exc:
        raise FactReviewError("fact_entity_type_invalid", 422) from exc


async def ensure_owner_entity_in_session(
    db: AsyncSession,
    owner_identity_id: str,
    actor: str,
    *,
    canonical_name: str,
    entity_type: MemoryEntityType | str = MemoryEntityType.person,
) -> dict[str, Any]:
    """Create or replay an owner-isolated ``MemoryEntity`` and its ``MemoryEntityAnchor``.

    Uses an owner-scoped ``canonical_key`` so two owners creating the same name
    receive distinct entity rows with zero shared-row correlation or alias bleed.
    """
    clean_name = normalize_value(canonical_name)
    if not clean_name or len(clean_name) > _ENTITY_NAME_MAX:
        raise FactReviewError("fact_entity_name_invalid", 422)
    resolved_type = _coerce_entity_type(entity_type)
    scoped_key = _owner_scoped_entity_key(owner_identity_id, resolved_type, clean_name)

    existing = await db.scalar(
        select(MemoryEntityAnchor).where(
            col(MemoryEntityAnchor.owner_identity_id) == owner_identity_id,
            col(MemoryEntityAnchor.entity_type) == resolved_type.value,
            col(MemoryEntityAnchor.canonical_key) == scoped_key,
        )
    )
    if existing is not None:
        return {
            "entity_id": existing.entity_id,
            "entity_type": existing.entity_type,
            "display_name": existing.display_name,
            "replayed": True,
        }

    now = get_clock().now(timezone.utc)
    try:
        async with db.begin_nested():
            entity = MemoryEntity(
                canonical_key=scoped_key,
                # Keep the raw display name exclusively in MemoryEntityAnchor so shared
                # memory_entities rows never expose owner-supplied names.
                canonical_name=scoped_key,
                entity_type=resolved_type,
                aliases_json="[]",
                created_at=now,
                updated_at=now,
            )
            db.add(entity)
            await db.flush()
            anchor = MemoryEntityAnchor(
                owner_identity_id=owner_identity_id,
                entity_id=entity.id,
                entity_type=resolved_type.value,
                canonical_key=scoped_key,
                display_name=clean_name,
                created_at=now,
                updated_at=now,
            )
            db.add(anchor)
            await db.flush()
    except IntegrityError as exc:
        replayed = await db.scalar(
            select(MemoryEntityAnchor).where(
                col(MemoryEntityAnchor.owner_identity_id) == owner_identity_id,
                col(MemoryEntityAnchor.entity_type) == resolved_type.value,
                col(MemoryEntityAnchor.canonical_key) == scoped_key,
            )
        )
        if replayed is not None:
            return {
                "entity_id": replayed.entity_id,
                "entity_type": replayed.entity_type,
                "display_name": replayed.display_name,
                "replayed": True,
            }
        raise FactReviewError("fact_entity_conflict") from exc

    _audit(
        db,
        actor=actor,
        event_type="memory_entity_anchored",
        summary="Owner entity anchored",
        details={"entity_id": entity.id, "entity_type": resolved_type.value},
    )
    return {
        "entity_id": entity.id,
        "entity_type": resolved_type.value,
        "display_name": clean_name,
        "replayed": False,
    }


async def ensure_owner_entity(
    operator,
    *,
    canonical_name: str,
    entity_type: MemoryEntityType | str = MemoryEntityType.person,
) -> dict[str, Any]:
    """Create or replay an owner-isolated entity record for the authenticated operator."""
    async with get_session() as db:
        await _writer(db)
        owner = await _owner(db, operator)
        return await ensure_owner_entity_in_session(
            db,
            owner,
            operator.principal.principal_id,
            canonical_name=canonical_name,
            entity_type=entity_type,
        )


async def list_owner_entities(operator, *, limit: int = PAGE_MAX) -> dict[str, Any]:
    """List explicit owner-anchored entities for the authenticated operator."""
    bounded = _page_limit(limit)
    async with get_session() as db:
        owner = await _owner(db, operator)
        rows = (
            await db.scalars(
                select(MemoryEntityAnchor)
                .where(col(MemoryEntityAnchor.owner_identity_id) == owner)
                .order_by(col(MemoryEntityAnchor.created_at), col(MemoryEntityAnchor.entity_id))
                .limit(bounded)
            )
        ).all()
        return {
            "entities": [
                {
                    "entity_id": row.entity_id,
                    "entity_type": row.entity_type,
                    "display_name": row.display_name,
                }
                for row in rows
            ]
        }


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
    quoted = await _check_source(db, owner_identity_id, candidate.source_kind, source_ref, excerpt)
    if quoted is not None:
        # Store what the message says, not the extractor's casing or spacing.
        excerpt = quoted
    await _entity_for_owner(db, owner_identity_id, candidate.entity_id)
    if candidate.object_entity_id is not None:
        if candidate.object_entity_id == candidate.entity_id:
            raise FactReviewError("fact_object_entity_invalid", 422)
        await _entity_for_owner(db, owner_identity_id, candidate.object_entity_id, "fact_object_entity_unavailable")
    if candidate.corrects_fact_id is not None:
        target = await _active_fact(db, owner_identity_id, candidate.corrects_fact_id)
        if target is None or target.entity_id != candidate.entity_id or target.predicate != candidate.predicate:
            raise FactReviewError("fact_correction_target_unavailable", 404)

    claim = claim_key(owner_identity_id, candidate.entity_id, candidate.predicate, value,
                      candidate.object_entity_id)
    request = request_key(owner_identity_id, claim, candidate.source_kind, source_ref)
    existing = await db.scalar(select(MemoryFactProposal).where(
        col(MemoryFactProposal.owner_identity_id) == owner_identity_id,
        col(MemoryFactProposal.request_idempotency_key) == request))
    if existing is not None:
        if existing.corrects_fact_id != candidate.corrects_fact_id:
            raise FactReviewError("fact_request_conflict")
        return proposal_projection(existing, replayed=True)
    pending = await db.scalar(select(MemoryFactProposal).where(
        col(MemoryFactProposal.owner_identity_id) == owner_identity_id,
        col(MemoryFactProposal.claim_key) == claim, col(MemoryFactProposal.status) == "proposed"))
    if pending is not None:
        if pending.corrects_fact_id != candidate.corrects_fact_id:
            # Replaying would silently drop (or add) a correction target.
            raise FactReviewError("fact_claim_pending")
        # The same claim is already waiting for review: one claim, one review.
        return proposal_projection(pending, replayed=True)
    active = await db.scalar(select(col(MemoryFact.fact_id)).where(
        col(MemoryFact.owner_identity_id) == owner_identity_id, col(MemoryFact.claim_key) == claim,
        col(MemoryFact.status) == "active"))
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
        clash = await db.scalar(select(col(MemoryFactProposal.proposal_id)).where(
            col(MemoryFactProposal.owner_identity_id) == owner_identity_id, col(MemoryFactProposal.claim_key) == claim,
            col(MemoryFactProposal.status) == "proposed"))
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
    if row.status == done and row.revision == expected_revision and (
            row.preview_digest == expected_preview_digest or row.preview_digest.startswith(REMOVED_PREFIX)):
        # A decided proposal replays its decision. When its evidence was later removed the
        # preview digest is replaced (it hashed the removed text), so the decision replays
        # on status and revision alone; a replay never has an effect.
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

    await _entity_for_owner(db, owner_identity_id, row.entity_id)
    if row.object_entity_id is not None:
        await _entity_for_owner(db, owner_identity_id, row.object_entity_id, "fact_object_entity_unavailable")
    await _check_source(db, owner_identity_id, row.source_kind, row.source_ref, row.source_excerpt)
    target = None
    if row.corrects_fact_id is not None:
        target = await _active_fact(db, owner_identity_id, row.corrects_fact_id)
        if target is None or target.entity_id != row.entity_id or target.predicate != row.predicate:
            raise FactReviewError("fact_correction_target_unavailable", 404)
    if await db.scalar(select(col(MemoryFact.fact_id)).where(
            col(MemoryFact.owner_identity_id) == owner_identity_id, col(MemoryFact.claim_key) == row.claim_key,
            col(MemoryFact.status) == "active")) is not None:
        raise FactReviewError("fact_claim_already_active")
    if PREDICATES[row.predicate] == "single":
        others = (await db.scalars(select(col(MemoryFact.fact_id)).where(
            col(MemoryFact.owner_identity_id) == owner_identity_id, col(MemoryFact.entity_id) == row.entity_id,
            col(MemoryFact.predicate) == row.predicate, col(MemoryFact.status) == "active"))).all()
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
        statement = select(MemoryFactProposal).where(col(MemoryFactProposal.owner_identity_id) == owner,
                                                      col(MemoryFactProposal.status) == status)
        if entity_id is not None:
            statement = statement.where(col(MemoryFactProposal.entity_id) == entity_id)
        if after is not None:
            created = _cursor_time(after[0])
            statement = statement.where(or_(
                col(MemoryFactProposal.created_at) > created,
                and_(col(MemoryFactProposal.created_at) == created, col(MemoryFactProposal.proposal_id) > after[1])))
        rows = (await db.scalars(statement.order_by(col(MemoryFactProposal.created_at),
                                                    col(MemoryFactProposal.proposal_id)).limit(limit + 1))).all()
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
        entity = await _entity_for_owner(db, owner, entity_id)
        statement = select(MemoryFact).where(col(MemoryFact.owner_identity_id) == owner, col(MemoryFact.entity_id) == entity_id)
        if not include_history:
            statement = statement.where(col(MemoryFact.status) == "active")
        if after is not None:
            created = _cursor_time(after[1])
            statement = statement.where(or_(
                col(MemoryFact.predicate) > after[0],
                and_(col(MemoryFact.predicate) == after[0], or_(
                    col(MemoryFact.created_at) > created,
                    and_(col(MemoryFact.created_at) == created, col(MemoryFact.fact_id) > after[2])))))
        rows = (await db.scalars(statement.order_by(col(MemoryFact.predicate), col(MemoryFact.created_at),
                                                    col(MemoryFact.fact_id)).limit(limit + 1))).all()
        facts = rows[:limit]
        next_cursor = (_encode_cursor([facts[-1].predicate, facts[-1].created_at.isoformat(), facts[-1].fact_id])
                       if len(rows) > limit else None)
        sources: dict[str, list[MemoryFactSource]] = {fact.fact_id: [] for fact in facts}
        if facts:
            for source in (await db.scalars(select(MemoryFactSource).where(
                    col(MemoryFactSource.owner_identity_id) == owner,
                    col(MemoryFactSource.fact_id).in_(list(sources))).order_by(
                    col(MemoryFactSource.created_at), col(MemoryFactSource.id)))).all():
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


def _removed_token() -> str:
    """A random replacement for a key or digest that hashed removed text."""
    return REMOVED_PREFIX + uuid.uuid4().hex


async def remove_conversation_sources_in_session(db: AsyncSession,
                                                 message_ids: list[str] | tuple[str, ...]) -> dict[str, int]:
    """Removing a conversation removes what was copied from it, in the caller's transaction.

    - every fact source citing one of the messages is deleted;
    - an active fact left with no source is retracted, unless the operator
      edited its value, in which case the operator's review becomes its source;
    - every proposal citing one of the messages loses its excerpt. A pending one
      is withdrawn. A withdrawn or rejected one also loses its value, and its
      claim and request keys (hashes of that value) become random tokens;
    - a pending correction of a fact retracted here is withdrawn;
    - a decided proposal keeps its status and revision, so its review replays.

    Facts are never re-created here; only the operator review writes a fact.
    """
    refs = sorted({str(ref) for ref in message_ids if ref})
    counts = {"sources_removed": 0, "facts_retracted": 0, "facts_kept_by_operator": 0,
              "proposals_withdrawn": 0, "corrections_withdrawn": 0}
    if not refs:
        return counts
    now = get_clock().now(timezone.utc)
    sources = (await db.scalars(select(MemoryFactSource).where(
        col(MemoryFactSource.source_kind) == "conversation_message",
        col(MemoryFactSource.source_ref).in_(refs)))).all()
    touched = sorted({source.fact_id for source in sources})
    for source in sources:
        await db.delete(source)
    counts["sources_removed"] = len(sources)
    await db.flush()
    retracted: list[str] = []
    for fact_id in touched:
        fact = await db.get(MemoryFact, fact_id)
        remaining = await db.scalar(select(col(MemoryFactSource.id)).where(
            col(MemoryFactSource.fact_id) == fact_id).limit(1))
        if fact is None or remaining is not None or fact.status != "active":
            continue
        if fact.operator_edited:
            db.add(MemoryFactSource(fact_id=fact.fact_id, owner_identity_id=fact.owner_identity_id,
                                    source_kind="operator", source_ref=fact.origin_proposal_id, source_excerpt=None,
                                    proposal_id=fact.origin_proposal_id, added_by="operator_edit_kept",
                                    created_at=now))
            counts["facts_kept_by_operator"] += 1
            continue
        fact.status = "retracted"
        fact.revision += 1
        fact.updated_at = now
        db.add(fact)
        retracted.append(fact.fact_id)
        counts["facts_retracted"] += 1
    proposals = (await db.scalars(select(MemoryFactProposal).where(
        col(MemoryFactProposal.source_kind) == "conversation_message",
        col(MemoryFactProposal.source_ref).in_(refs)))).all()
    for proposal in proposals:
        proposal.source_excerpt = None
        if proposal.status == "proposed":
            proposal.status = "withdrawn"
            counts["proposals_withdrawn"] += 1
        if proposal.status in {"withdrawn", "rejected"}:
            # Never reviewed into a fact: the value came from the removed text.
            proposal.value_text = ""
            proposal.claim_key = _removed_token()
            proposal.original_claim_key = _removed_token()
            proposal.request_idempotency_key = _removed_token()
        elif proposal.original_claim_key != proposal.claim_key:
            # Accepted after an edit: the pre-edit value came from the removed text.
            proposal.original_claim_key = _removed_token()
        # The digest hashed the removed excerpt. Status and revision stay, so a
        # replayed review of a decided proposal still answers its decision.
        proposal.preview_digest = _removed_token()
        proposal.updated_at = now
        db.add(proposal)
    if retracted:
        stuck = (await db.scalars(select(MemoryFactProposal).where(
            col(MemoryFactProposal.status) == "proposed",
            col(MemoryFactProposal.corrects_fact_id).in_(retracted)))).all()
        for proposal in stuck:
            # Its correction target is gone; it could never be accepted and would hold the pending slot.
            proposal.status = "withdrawn"
            proposal.revision += 1
            proposal.updated_at = now
            proposal.preview_digest = preview_digest(proposal)
            db.add(proposal)
            counts["corrections_withdrawn"] += 1
    await db.flush()
    if any(counts.values()):
        _audit(db, actor="system", event_type="memory_fact_sources_removed",
               summary="Conversation deleted: fact sources removed",
               details={**counts, "source_kind": "conversation_message"})
        invalidate_bounded_guardian_snapshot_cache()
    return counts


def _chunked(items: Sequence[str], size: int = _SQLITE_IN_CHUNK) -> list[list[str]]:
    return [list(items[idx : idx + size]) for idx in range(0, len(items), size)]


def _mark_snapshots_for_post_commit_invalidation(db: AsyncSession) -> None:
    sync_session = getattr(db, "sync_session", None)
    if sync_session is not None:
        sync_session.info["_fact_cascade_invalidate_snapshots"] = True
    else:
        invalidate_bounded_guardian_snapshot_cache()


async def _remove_derived_sources_in_session(
    db: AsyncSession,
    *,
    source_kind: FactSourceKind,
    source_refs: Sequence[str],
    summary: str,
    invalidate_snapshots: bool = True,
) -> dict[str, int]:
    """Atomically retract facts and scrub proposals derived from removed memory/connector sources."""
    refs = sorted({str(ref) for ref in source_refs if ref})
    counts = {
        "sources_removed": 0,
        "facts_retracted": 0,
        "proposals_withdrawn": 0,
        "corrections_withdrawn": 0,
    }
    if not refs:
        return counts
    now = get_clock().now(timezone.utc)
    sources: list[MemoryFactSource] = []
    for chunk in _chunked(refs):
        sources.extend(
            (
                await db.scalars(
                    select(MemoryFactSource).where(
                        col(MemoryFactSource.source_kind) == source_kind.value,
                        col(MemoryFactSource.source_ref).in_(chunk),
                    )
                )
            ).all()
        )
    touched = sorted({source.fact_id for source in sources})
    for source in sources:
        await db.delete(source)
    counts["sources_removed"] = len(sources)
    await db.flush()

    retracted: list[str] = []
    for fact_id in touched:
        fact = await db.get(MemoryFact, fact_id)
        remaining = await db.scalar(
            select(col(MemoryFactSource.id)).where(col(MemoryFactSource.fact_id) == fact_id).limit(1)
        )
        if fact is None or remaining is not None or fact.status != "active":
            continue
        fact.status = "retracted"
        fact.revision += 1
        fact.updated_at = now
        db.add(fact)
        retracted.append(fact.fact_id)
        counts["facts_retracted"] += 1

    proposals: list[MemoryFactProposal] = []
    for chunk in _chunked(refs):
        proposals.extend(
            (
                await db.scalars(
                    select(MemoryFactProposal).where(
                        col(MemoryFactProposal.source_kind) == source_kind.value,
                        col(MemoryFactProposal.source_ref).in_(chunk),
                    )
                )
            ).all()
        )
    for proposal in proposals:
        proposal.source_excerpt = None
        if proposal.status == "proposed":
            proposal.status = "withdrawn"
            counts["proposals_withdrawn"] += 1
        if proposal.status in {"withdrawn", "rejected"}:
            proposal.value_text = ""
            proposal.claim_key = _removed_token()
            proposal.original_claim_key = _removed_token()
            proposal.request_idempotency_key = _removed_token()
        elif proposal.original_claim_key != proposal.claim_key:
            proposal.original_claim_key = _removed_token()
        proposal.preview_digest = _removed_token()
        proposal.updated_at = now
        db.add(proposal)

    if retracted:
        stuck: list[MemoryFactProposal] = []
        for chunk in _chunked(retracted):
            stuck.extend(
                (
                    await db.scalars(
                        select(MemoryFactProposal).where(
                            col(MemoryFactProposal.status) == "proposed",
                            col(MemoryFactProposal.corrects_fact_id).in_(chunk),
                        )
                    )
                ).all()
            )
        for proposal in stuck:
            proposal.status = "withdrawn"
            proposal.revision += 1
            proposal.updated_at = now
            proposal.preview_digest = preview_digest(proposal)
            db.add(proposal)
            counts["corrections_withdrawn"] += 1

    await db.flush()
    if any(counts.values()):
        _audit(
            db,
            actor="system",
            event_type="memory_fact_sources_removed",
            summary=summary,
            details={**counts, "source_kind": source_kind.value},
        )
        if invalidate_snapshots:
            _mark_snapshots_for_post_commit_invalidation(db)
    return counts


async def remove_memory_sources_in_session(
    db: AsyncSession,
    memory_ids: Sequence[str],
    *,
    invalidate_snapshots: bool = True,
) -> dict[str, int]:
    """Atomically retract facts and scrub proposals citing forgotten/tombstoned Memory rows."""
    return await _remove_derived_sources_in_session(
        db,
        source_kind=FactSourceKind.MEMORY,
        source_refs=memory_ids,
        summary="Memory forgotten or tombstoned: fact sources removed",
        invalidate_snapshots=invalidate_snapshots,
    )


async def remove_connector_sources_in_session(
    db: AsyncSession,
    evidence_ids: Sequence[str],
    *,
    invalidate_snapshots: bool = True,
) -> dict[str, int]:
    """Atomically retract facts and scrub proposals citing purged/deleted ConnectorEvidence rows."""
    return await _remove_derived_sources_in_session(
        db,
        source_kind=FactSourceKind.CONNECTOR_ITEM,
        source_refs=evidence_ids,
        summary="Connector evidence purged: fact sources removed",
        invalidate_snapshots=invalidate_snapshots,
    )


async def remove_connector_connection_sources_in_session(
    db: AsyncSession,
    connection_id: str,
    *,
    invalidate_snapshots: bool = True,
) -> dict[str, int]:
    """Atomically retract all facts/proposals derived from every evidence row of a connection."""
    evidence_ids = (
        await db.scalars(
            select(col(ConnectorEvidence.evidence_id)).where(
                col(ConnectorEvidence.connection_id) == connection_id
            )
        )
    ).all()
    return await remove_connector_sources_in_session(
        db,
        list(evidence_ids),
        invalidate_snapshots=invalidate_snapshots,
    )


async def retract_fact_in_session(
    db: AsyncSession,
    owner_identity_id: str,
    actor: str,
    fact_id: str,
    *,
    entity_id: str | None = None,
    expected_revision: int | None = None,
    reason: str = "operator_forget",
) -> dict[str, Any]:
    """Retract one active fact owned by the operator, with audit trail and snapshot invalidation."""
    fact = await db.get(MemoryFact, fact_id)
    if (
        fact is None
        or fact.owner_identity_id != owner_identity_id
        or (entity_id is not None and fact.entity_id != entity_id)
    ):
        raise FactReviewError("fact_not_found", 404)
    if fact.status != "active":
        raise FactReviewError("fact_not_active", 409)
    if expected_revision is not None and fact.revision != expected_revision:
        raise FactReviewError("fact_revision_conflict", 409)

    now = get_clock().now(timezone.utc)
    fact.status = "retracted"
    fact.revision += 1
    fact.updated_at = now
    db.add(fact)

    stuck = (
        await db.scalars(
            select(MemoryFactProposal).where(
                col(MemoryFactProposal.owner_identity_id) == owner_identity_id,
                col(MemoryFactProposal.status) == "proposed",
                col(MemoryFactProposal.corrects_fact_id) == fact.fact_id,
            )
        )
    ).all()
    corrections_withdrawn = 0
    for proposal in stuck:
        proposal.status = "withdrawn"
        proposal.revision += 1
        proposal.updated_at = now
        proposal.preview_digest = preview_digest(proposal)
        db.add(proposal)
        corrections_withdrawn += 1

    safe_reason = _identifier(reason or "operator_forget", "fact_retract_reason_invalid")
    receipt = _audit(
        db,
        actor=actor,
        event_type="memory_fact_retracted",
        summary="Fact retracted by operator",
        details={
            "fact_id": fact.fact_id,
            "entity_id": fact.entity_id,
            "predicate": fact.predicate,
            "revision": fact.revision,
            "reason": safe_reason,
            "corrections_withdrawn": corrections_withdrawn,
        },
    )
    await db.flush()
    _mark_snapshots_for_post_commit_invalidation(db)
    return {
        "fact_id": fact.fact_id,
        "entity_id": fact.entity_id,
        "status": fact.status,
        "revision": fact.revision,
        "receipt_ref": receipt,
        "corrections_withdrawn": corrections_withdrawn,
    }


async def retract_fact(
    operator,
    fact_id: str,
    *,
    entity_id: str | None = None,
    expected_revision: int | None = None,
    reason: str = "operator_forget",
) -> dict[str, Any]:
    async with get_session() as db:
        await _writer(db)
        owner = await _owner(db, operator)
        return await retract_fact_in_session(
            db,
            owner,
            operator.principal.principal_id,
            fact_id,
            entity_id=entity_id,
            expected_revision=expected_revision,
            reason=reason,
        )


def _remove_derived_sources_sync(
    session: OrmSession,
    *,
    source_kind: FactSourceKind,
    source_refs: Sequence[str],
    summary: str,
) -> dict[str, int]:
    """Synchronous in-transaction cascade used by SQLAlchemy before_commit hooks."""
    refs = sorted({str(ref) for ref in source_refs if ref})
    counts = {
        "sources_removed": 0,
        "facts_retracted": 0,
        "proposals_withdrawn": 0,
        "corrections_withdrawn": 0,
    }
    if not refs:
        return counts
    now = get_clock().now(timezone.utc)
    sources: list[MemoryFactSource] = []
    for chunk in _chunked(refs):
        sources.extend(
            session.scalars(
                select(MemoryFactSource).where(
                    col(MemoryFactSource.source_kind) == source_kind.value,
                    col(MemoryFactSource.source_ref).in_(chunk),
                )
            ).all()
        )
    touched = sorted({source.fact_id for source in sources})
    for source in sources:
        session.delete(source)
    counts["sources_removed"] = len(sources)
    if sources:
        session.flush()

    retracted: list[str] = []
    for fact_id in touched:
        fact = session.get(MemoryFact, fact_id)
        remaining = session.scalar(
            select(col(MemoryFactSource.id)).where(col(MemoryFactSource.fact_id) == fact_id).limit(1)
        )
        if fact is None or remaining is not None or fact.status != "active":
            continue
        fact.status = "retracted"
        fact.revision += 1
        fact.updated_at = now
        session.add(fact)
        retracted.append(fact.fact_id)
        counts["facts_retracted"] += 1

    proposals: list[MemoryFactProposal] = []
    for chunk in _chunked(refs):
        proposals.extend(
            session.scalars(
                select(MemoryFactProposal).where(
                    col(MemoryFactProposal.source_kind) == source_kind.value,
                    col(MemoryFactProposal.source_ref).in_(chunk),
                )
            ).all()
        )
    for proposal in proposals:
        proposal.source_excerpt = None
        if proposal.status == "proposed":
            proposal.status = "withdrawn"
            counts["proposals_withdrawn"] += 1
        if proposal.status in {"withdrawn", "rejected"}:
            proposal.value_text = ""
            proposal.claim_key = _removed_token()
            proposal.original_claim_key = _removed_token()
            proposal.request_idempotency_key = _removed_token()
        elif proposal.original_claim_key != proposal.claim_key:
            proposal.original_claim_key = _removed_token()
        proposal.preview_digest = _removed_token()
        proposal.updated_at = now
        session.add(proposal)

    if retracted:
        stuck: list[MemoryFactProposal] = []
        for chunk in _chunked(retracted):
            stuck.extend(
                session.scalars(
                    select(MemoryFactProposal).where(
                        col(MemoryFactProposal.status) == "proposed",
                        col(MemoryFactProposal.corrects_fact_id).in_(chunk),
                    )
                ).all()
            )
        for proposal in stuck:
            proposal.status = "withdrawn"
            proposal.revision += 1
            proposal.updated_at = now
            proposal.preview_digest = preview_digest(proposal)
            session.add(proposal)
            counts["corrections_withdrawn"] += 1

    if any(counts.values()) or proposals:
        session.flush()
    if any(counts.values()):
        _audit(
            session,
            actor="system",
            event_type="memory_fact_sources_removed",
            summary=summary,
            details={**counts, "source_kind": source_kind.value},
        )
        session.flush()
        session.info["_fact_cascade_invalidate_snapshots"] = True
    return counts


def _dead_memory_predicate(ref_col: Any) -> Any:
    live_memory = exists(
        select(1).where(
            col(Memory.id) == ref_col,
            col(Memory.status) == MemoryStatus.active,
            col(Memory.content) != _FORGOTTEN_MEMORY_SENTINEL,
        )
    )
    tombstoned = exists(
        select(1).where(col(MemoryTombstone.memory_id) == ref_col)
    )
    return or_(~live_memory, tombstoned)


def _dead_connector_predicate(ref_col: Any) -> Any:
    live_evidence = exists(
        select(1).where(
            col(ConnectorEvidence.evidence_id) == ref_col,
            col(ConnectorEvidence.body_cipher).is_not(None),
            col(ConnectorEvidence.purged_at).is_(None),
        )
    )
    return ~live_evidence


def _dead_memory_source_refs_sync(session: OrmSession) -> list[str]:
    """Identify cited Memory refs that are missing, non-active, forgotten, or tombstoned via SQL EXISTS."""
    source_refs = set(
        session.scalars(
            select(col(MemoryFactSource.source_ref))
            .distinct()
            .where(
                col(MemoryFactSource.source_kind) == FactSourceKind.MEMORY.value,
                _dead_memory_predicate(col(MemoryFactSource.source_ref)),
            )
        ).all()
    )
    proposal_refs = set(
        session.scalars(
            select(col(MemoryFactProposal.source_ref))
            .distinct()
            .where(
                col(MemoryFactProposal.source_kind) == FactSourceKind.MEMORY.value,
                or_(
                    col(MemoryFactProposal.status) == "proposed",
                    col(MemoryFactProposal.source_excerpt).is_not(None),
                ),
                _dead_memory_predicate(col(MemoryFactProposal.source_ref)),
            )
        ).all()
    )
    return sorted(source_refs | proposal_refs)


def _dead_connector_source_refs_sync(session: OrmSession) -> list[str]:
    """Identify cited ConnectorEvidence refs that are missing, unencrypted/purged, or deleted via SQL EXISTS."""
    source_refs = set(
        session.scalars(
            select(col(MemoryFactSource.source_ref))
            .distinct()
            .where(
                col(MemoryFactSource.source_kind) == FactSourceKind.CONNECTOR_ITEM.value,
                _dead_connector_predicate(col(MemoryFactSource.source_ref)),
            )
        ).all()
    )
    proposal_refs = set(
        session.scalars(
            select(col(MemoryFactProposal.source_ref))
            .distinct()
            .where(
                col(MemoryFactProposal.source_kind) == FactSourceKind.CONNECTOR_ITEM.value,
                or_(
                    col(MemoryFactProposal.status) == "proposed",
                    col(MemoryFactProposal.source_excerpt).is_not(None),
                ),
                _dead_connector_predicate(col(MemoryFactProposal.source_ref)),
            )
        ).all()
    )
    return sorted(source_refs | proposal_refs)


def _verify_dead_memory_ids_sync(session: OrmSession, candidate_ids: Sequence[str]) -> set[str]:
    """Re-verify candidate Memory IDs against live in-transaction DB state before cascading."""
    refs = sorted({str(ref) for ref in candidate_ids if ref})
    dead: set[str] = set()
    for chunk in _chunked(refs):
        live = set(
            session.scalars(
                select(col(Memory.id)).where(
                    col(Memory.id).in_(chunk),
                    col(Memory.status) == MemoryStatus.active,
                    col(Memory.content) != _FORGOTTEN_MEMORY_SENTINEL,
                )
            ).all()
        )
        tombstoned = set(
            session.scalars(
                select(col(MemoryTombstone.memory_id)).where(
                    col(MemoryTombstone.memory_id).in_(chunk)
                )
            ).all()
        )
        dead.update(ref for ref in chunk if ref not in live or ref in tombstoned)
    return dead


def _verify_dead_connector_ids_sync(session: OrmSession, candidate_ids: Sequence[str]) -> set[str]:
    """Re-verify candidate ConnectorEvidence IDs against live in-transaction DB state before cascading."""
    refs = sorted({str(ref) for ref in candidate_ids if ref})
    dead: set[str] = set()
    for chunk in _chunked(refs):
        live = set(
            session.scalars(
                select(col(ConnectorEvidence.evidence_id)).where(
                    col(ConnectorEvidence.evidence_id).in_(chunk),
                    col(ConnectorEvidence.body_cipher).is_not(None),
                    col(ConnectorEvidence.purged_at).is_(None),
                )
            ).all()
        )
        dead.update(ref for ref in chunk if ref not in live)
    return dead


def _update_modified_columns(orm_execute_state: Any) -> set[str] | None:
    """Return the SET column names of a Core UPDATE statement, or None when conservative fallback is needed."""
    statement = orm_execute_state.statement
    columns: set[str] = set()
    values = getattr(statement, "_values", None) or {}
    if values:
        columns.update(str(getattr(key, "key", key)) for key in values)
    for multi in getattr(statement, "_multi_values", ()) or ():
        for row in multi:
            if isinstance(row, dict):
                columns.update(str(getattr(key, "key", key)) for key in row)
    if columns:
        return columns
    parameters = orm_execute_state.parameters
    if isinstance(parameters, dict):
        parameters = [parameters]
    for row in parameters or ():
        if isinstance(row, dict):
            columns.update(str(key) for key in row)
    return columns or None


def _upsert_modified_columns(statement: Any) -> set[str] | None:
    """Return updated column names for INSERT ... ON CONFLICT DO UPDATE, empty set for DO NOTHING, or None."""
    post_clause = getattr(statement, "_post_values_clause", None)
    if post_clause is None:
        return set()
    update_values = getattr(post_clause, "update_values_to_set", None)
    if update_values:
        columns: set[str] = set()
        for entry in update_values:
            if isinstance(entry, tuple) and len(entry) >= 1:
                columns.add(str(getattr(entry[0], "key", entry[0])))
        return columns or None
    if "DoNothing" in type(post_clause).__name__:
        return set()
    return None


def _record_pending_session_changes(session: OrmSession) -> None:
    """Record candidate Memory or ConnectorEvidence IDs whose status/body changed in this session.

    IDs recorded here are strictly candidates and are always re-verified against live
    in-transaction DB state inside ``_facts_before_commit_hook`` after flushing so
    savepoint rollbacks or in-session status reversions never retract live facts.
    """
    if session.info.get("_fact_cascade_running"):
        return
    memory_ids: set[str] = session.info.setdefault("_fact_cascade_memory_ids", set())
    connector_ids: set[str] = session.info.setdefault("_fact_cascade_connector_ids", set())

    for obj in session.new:
        if isinstance(obj, MemoryTombstone) and obj.memory_id:
            memory_ids.add(str(obj.memory_id))
    for obj in session.deleted:
        if isinstance(obj, Memory) and obj.id:
            memory_ids.add(str(obj.id))
        elif isinstance(obj, ConnectorEvidence) and obj.evidence_id:
            connector_ids.add(str(obj.evidence_id))
    for obj in session.dirty:
        if isinstance(obj, Memory) and obj.id:
            if obj.status != MemoryStatus.active or obj.content == _FORGOTTEN_MEMORY_SENTINEL:
                memory_ids.add(str(obj.id))
        elif isinstance(obj, ConnectorEvidence) and obj.evidence_id:
            if obj.body_cipher is None or obj.purged_at is not None:
                connector_ids.add(str(obj.evidence_id))


def _facts_before_flush_hook(session: OrmSession, _flush_context: Any, _instances: Any) -> None:
    """Record candidate Memory or ConnectorEvidence IDs before flush."""
    _record_pending_session_changes(session)


def _facts_do_orm_execute_hook(orm_execute_state: Any) -> None:
    """Detect Core DELETE, column-relevant UPDATE, and UPSERT on memories/tombstones/connector_evidence.

    Note: raw SQL ``text()`` mutations on ``memories`` or ``connector_evidence`` bypass
    ORM statement inspection and must call ``remove_memory_sources_in_session`` or
    ``remove_connector_sources_in_session`` explicitly in the same transaction.
    """
    session = orm_execute_state.session
    if session is None or session.info.get("_fact_cascade_running"):
        return
    if not (orm_execute_state.is_delete or orm_execute_state.is_update or orm_execute_state.is_insert):
        return
    statement = orm_execute_state.statement
    table = getattr(statement, "table", None)
    table_name = getattr(table, "name", None)
    if table_name == "memories":
        if orm_execute_state.is_delete:
            session.info["_fact_cascade_scan_memory"] = True
        elif orm_execute_state.is_update:
            cols = _update_modified_columns(orm_execute_state)
            if cols is None or bool(cols & _MEMORY_CASCADE_COLUMNS):
                session.info["_fact_cascade_scan_memory"] = True
        elif orm_execute_state.is_insert and getattr(statement, "_post_values_clause", None) is not None:
            cols = _upsert_modified_columns(statement)
            if cols is None or bool(cols & _MEMORY_CASCADE_COLUMNS):
                session.info["_fact_cascade_scan_memory"] = True
    elif table_name == "memory_tombstones" and orm_execute_state.is_insert:
        session.info["_fact_cascade_scan_memory"] = True
    elif table_name == "connector_evidence":
        if orm_execute_state.is_delete:
            session.info["_fact_cascade_scan_connector"] = True
        elif orm_execute_state.is_update:
            cols = _update_modified_columns(orm_execute_state)
            if cols is None or bool(cols & _CONNECTOR_CASCADE_COLUMNS):
                session.info["_fact_cascade_scan_connector"] = True
        elif orm_execute_state.is_insert and getattr(statement, "_post_values_clause", None) is not None:
            cols = _upsert_modified_columns(statement)
            if cols is None or bool(cols & _CONNECTOR_CASCADE_COLUMNS):
                session.info["_fact_cascade_scan_connector"] = True


def _facts_before_commit_hook(session: OrmSession) -> None:
    """Execute atomic fact deletion cascades inside the committing transaction."""
    if session.info.get("_fact_cascade_running"):
        return
    # before_commit runs before autoflush; capture unflushed ORM mutations as candidates.
    _record_pending_session_changes(session)
    candidate_memory_ids = set(session.info.pop("_fact_cascade_memory_ids", set()))
    candidate_connector_ids = set(session.info.pop("_fact_cascade_connector_ids", set()))
    scan_memory = bool(session.info.pop("_fact_cascade_scan_memory", False))
    scan_connector = bool(session.info.pop("_fact_cascade_scan_connector", False))
    if not (candidate_memory_ids or candidate_connector_ids or scan_memory or scan_connector):
        return
    session.info["_fact_cascade_running"] = True
    try:
        # Flush pending ORM mutations first so re-verification sees final in-transaction DB state.
        if session.new or session.dirty or session.deleted:
            session.flush()
        bind = session.get_bind()
        if bind is None or not sa_inspect(session.connection()).has_table("memory_fact_sources"):
            return
        dead_memory_ids: set[str] = set()
        if candidate_memory_ids:
            dead_memory_ids.update(_verify_dead_memory_ids_sync(session, sorted(candidate_memory_ids)))
        if scan_memory:
            dead_memory_ids.update(_dead_memory_source_refs_sync(session))

        dead_connector_ids: set[str] = set()
        if candidate_connector_ids:
            dead_connector_ids.update(_verify_dead_connector_ids_sync(session, sorted(candidate_connector_ids)))
        if scan_connector:
            dead_connector_ids.update(_dead_connector_source_refs_sync(session))

        if dead_memory_ids:
            _remove_derived_sources_sync(
                session,
                source_kind=FactSourceKind.MEMORY,
                source_refs=sorted(dead_memory_ids),
                summary="Memory forgotten or tombstoned: fact sources removed",
            )
        if dead_connector_ids:
            _remove_derived_sources_sync(
                session,
                source_kind=FactSourceKind.CONNECTOR_ITEM,
                source_refs=sorted(dead_connector_ids),
                summary="Connector evidence purged: fact sources removed",
            )
    finally:
        session.info.pop("_fact_cascade_running", None)


def _facts_after_commit_hook(session: OrmSession) -> None:
    if session.info.pop("_fact_cascade_invalidate_snapshots", False):
        invalidate_bounded_guardian_snapshot_cache()


def _facts_after_rollback_hook(session: OrmSession) -> None:
    for key in (
        "_fact_cascade_memory_ids",
        "_fact_cascade_connector_ids",
        "_fact_cascade_scan_memory",
        "_fact_cascade_scan_connector",
        "_fact_cascade_invalidate_snapshots",
        "_fact_cascade_running",
    ):
        session.info.pop(key, None)


def _facts_after_soft_rollback_hook(session: OrmSession, previous_transaction: Any) -> None:
    """Clear cascade state on root transaction rollback; savepoint candidates re-verify before commit."""
    if getattr(previous_transaction, "parent", None) is None:
        _facts_after_rollback_hook(session)


sa_event.listen(OrmSession, "before_flush", _facts_before_flush_hook)
sa_event.listen(OrmSession, "do_orm_execute", _facts_do_orm_execute_hook)
sa_event.listen(OrmSession, "before_commit", _facts_before_commit_hook)
sa_event.listen(OrmSession, "after_commit", _facts_after_commit_hook)
sa_event.listen(OrmSession, "after_rollback", _facts_after_rollback_hook)
sa_event.listen(OrmSession, "after_soft_rollback", _facts_after_soft_rollback_hook)


# ─── Bounded deterministic fact extraction (#1313) ───────

_SEGMENT_SPLIT_RE = re.compile(r"[\r\n]+|(?<=[.!?])\s+")
_EXTRACTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("role", re.compile(r"\b(?:role(?:\s+is)?|title(?:\s+is)?)\s*:\s*([^.;\n]{2,160})", re.IGNORECASE)),
    ("role", re.compile(r"\b(?:works as|serves as|acts as|is the|is a)\s+([A-Za-z0-9][^.;,\n]{2,120})", re.IGNORECASE)),
    ("located_in", re.compile(r"\b(?:located in|based in|lives in|relocated to)\s+([A-Za-z0-9][^.;,\n]{2,120})", re.IGNORECASE)),
    ("works_on", re.compile(r"\b(?:works on|working on|leads|leading|maintains|owns|building)\s+([A-Za-z0-9][^.;\n]{2,160})", re.IGNORECASE)),
    ("member_of", re.compile(r"\b(?:member of|joined|part of|belongs to)\s+([A-Za-z0-9][^.;,\n]{2,120})", re.IGNORECASE)),
    ("prefers", re.compile(r"\b(?:always prefers|prefers|preferring)\s+([A-Za-z0-9][^.;\n]{2,160})", re.IGNORECASE)),
    ("committed_to", re.compile(r"\b(?:committed to|decided to|agreed to|will ship|decision\s*:)\s*([A-Za-z0-9][^.;\n]{2,180})", re.IGNORECASE)),
    ("note", re.compile(r"\b(?:note|summary|repo|project)\s*:\s*([^.;\n]{3,200})", re.IGNORECASE)),
)


def _safe_extractor_id(prefix: str, suffix: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:-]+", "-", suffix.strip()).strip("-._:") or "item"
    candidate = f"{prefix}.{cleaned}.v1"[:120]
    return _identifier(candidate, "fact_extractor_invalid")


def _extract_candidates_from_text(
    *,
    source_kind: FactSourceKind,
    source_ref: str,
    text: str,
    entity_id: str,
    extractor: str,
    object_entity_id: str | None = None,
    max_candidates: int = DEFAULT_MAX_EXTRACTED_FACTS,
) -> list[FactCandidate]:
    """Deterministically extract bounded, verbatim-cited FactCandidates (zero LLM calls)."""
    if max_candidates <= 0:
        return []
    bounded_limit = min(max_candidates, PAGE_MAX)
    clean_ref = _identifier(source_ref, "fact_source_ref_invalid")
    clean_extractor = _identifier(extractor, "fact_extractor_invalid")
    full_text = str(text or "")
    if not full_text.strip():
        return []
    if len(full_text) > MAX_EXTRACTION_CHARS:
        ws_cut = max(
            full_text.rfind(" ", 0, MAX_EXTRACTION_CHARS + 1),
            full_text.rfind("\n", 0, MAX_EXTRACTION_CHARS + 1),
            full_text.rfind("\r", 0, MAX_EXTRACTION_CHARS + 1),
            full_text.rfind("\t", 0, MAX_EXTRACTION_CHARS + 1),
        )
        if ws_cut <= 0:
            return []
        bounded_text = full_text[:ws_cut]
    else:
        bounded_text = full_text
    if not bounded_text.strip():
        return []

    candidates: list[FactCandidate] = []
    seen: set[tuple[str, str]] = set()
    segments = [seg.strip() for seg in _SEGMENT_SPLIT_RE.split(bounded_text) if seg.strip()]
    for segment in segments[:MAX_EXTRACTION_SEGMENTS]:
        for predicate, pattern in _EXTRACTION_RULES:
            if predicate not in PREDICATES:
                continue
            for match in pattern.finditer(segment):
                raw_value = normalize_value(match.group(1).strip(" .,:;\"'"))
                if not raw_value or len(raw_value) > VALUE_MAX:
                    continue
                dedupe = (predicate, value_key(raw_value))
                if dedupe in seen:
                    continue
                raw_excerpt = normalize_value(match.group(0))
                if len(value_key(raw_excerpt)) < EXCERPT_MIN:
                    raw_excerpt = normalize_value(segment)
                if len(raw_excerpt) > EXCERPT_MAX:
                    raw_excerpt = raw_excerpt[:EXCERPT_MAX].rsplit(" ", 1)[0].strip()
                # Validate verbatim whole-word quote against the full untruncated source text
                # so truncation near MAX_EXTRACTION_CHARS can never produce a mid-word prefix.
                quoted = quoted_slice(full_text, raw_excerpt)
                if quoted is None or len(value_key(quoted)) < EXCERPT_MIN or len(quoted) > EXCERPT_MAX:
                    continue
                seen.add(dedupe)
                candidates.append(
                    FactCandidate(
                        entity_id=entity_id,
                        predicate=predicate,
                        value_text=raw_value,
                        source_kind=source_kind.value,
                        source_ref=clean_ref,
                        object_entity_id=object_entity_id,
                        source_excerpt=quoted,
                        extractor=clean_extractor,
                    )
                )
                if len(candidates) >= bounded_limit:
                    return candidates
    return candidates


def extract_facts_from_connector_evidence(
    evidence_id: str,
    text: str,
    *,
    entity_id: str,
    connector_id: str = "connector",
    object_entity_id: str | None = None,
    max_candidates: int = DEFAULT_MAX_EXTRACTED_FACTS,
) -> list[FactCandidate]:
    """Deterministically extract cited FactCandidates from consented Slack/M365/Gmail/Calendar evidence."""
    extractor = _safe_extractor_id("deterministic.connector", connector_id)
    return _extract_candidates_from_text(
        source_kind=FactSourceKind.CONNECTOR_ITEM,
        source_ref=evidence_id,
        text=text,
        entity_id=entity_id,
        extractor=extractor,
        object_entity_id=object_entity_id,
        max_candidates=max_candidates,
    )


def extract_facts_from_memory_records(
    records: Sequence[Memory | tuple[str, str] | dict[str, Any]],
    *,
    entity_id: str,
    object_entity_id: str | None = None,
    max_candidates: int = DEFAULT_MAX_EXTRACTED_FACTS,
) -> list[FactCandidate]:
    """Deterministically extract cited FactCandidates from active canonical Memory records."""
    if max_candidates <= 0:
        return []
    bounded_limit = min(max_candidates, PAGE_MAX)
    results: list[FactCandidate] = []
    seen: set[tuple[str, str]] = set()
    for record in records[:MAX_EXTRACTION_RECORDS]:
        if len(results) >= bounded_limit:
            break
        memory_id = ""
        text = ""
        if isinstance(record, Memory):
            if record.status != MemoryStatus.active or record.content == _FORGOTTEN_MEMORY_SENTINEL:
                continue
            memory_id = record.id
            text = record.content
        elif isinstance(record, tuple) and len(record) == 2:
            memory_id = str(record[0] or "")
            text = str(record[1] or "")
        elif isinstance(record, dict):
            if str(record.get("status", "active")).lower() not in {"active", "memorystatus.active"}:
                continue
            memory_id = str(record.get("id") or record.get("memory_id") or "")
            text = str(record.get("content") or record.get("summary") or "")
        if not memory_id or not text.strip() or text == _FORGOTTEN_MEMORY_SENTINEL:
            continue
        extracted = _extract_candidates_from_text(
            source_kind=FactSourceKind.MEMORY,
            source_ref=memory_id,
            text=text,
            entity_id=entity_id,
            extractor="deterministic.memory.v1",
            object_entity_id=object_entity_id,
            max_candidates=bounded_limit - len(results),
        )
        for candidate in extracted:
            key = (candidate.predicate, value_key(candidate.value_text))
            if key in seen:
                continue
            seen.add(key)
            results.append(candidate)
            if len(results) >= bounded_limit:
                break
    return results

from __future__ import annotations

import asyncio
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, or_, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlmodel import col, select

from src.approval.runtime import get_current_trust_principal
from src.db.engine import get_session
from src.db.fact_models import MemoryFact
from src.db.models import Memory, MemoryEntity, MemoryEpisode, MemoryStatus, OperatorIdentity, OperatorSession
from src.security.trust_contract import PrincipalType
from src.memory.repository import (
    _canonical_memory_deletion_marker,
    _canonical_memory_without_tombstone_clause,
    _ordinary_model_memory_clause,
    memory_repository,
)
from src.memory.types import bucket_name_for_kind
from src.memory.vector_store import search_with_status

logger = logging.getLogger(__name__)


_STOPWORDS = {
    "about",
    "after",
    "before",
    "could",
    "does",
    "from",
    "have",
    "into",
    "last",
    "matters",
    "next",
    "right",
    "should",
    "that",
    "them",
    "they",
    "this",
    "today",
    "what",
    "when",
    "where",
    "which",
    "while",
    "who",
    "with",
}

_POSITIVE_CUES = (
    "active",
    "available",
    "on track",
    "preferred",
    "prefers",
    "ready",
)

_NEGATIVE_CUES = (
    "avoid",
    "blocked",
    "canceled",
    "cancelled",
    "delayed",
    "dislike",
    "dislikes",
    "failed",
    "not helpful",
    "paused",
)


@dataclass(frozen=True)
class HybridMemoryHit:
    text: str
    bucket: str
    source: str
    score: float
    created_at: datetime | None = None


@dataclass(frozen=True)
class HybridMemoryRetrievalResult:
    context: str
    buckets: dict[str, tuple[str, ...]]
    degraded: bool
    hits: tuple[HybridMemoryHit, ...]
    diagnostics: tuple[dict[str, object], ...] = ()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_text(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.strip().split())


def _memory_hit_text(memory: Memory) -> str:
    if memory.kind.value == "procedural":
        return _normalize_text(memory.content or memory.summary)
    return _normalize_text(memory.summary or memory.content)


def _query_terms(query: str) -> tuple[str, ...]:
    terms: list[str] = []
    seen: set[str] = set()
    for raw in re.findall(r"[a-z0-9]+", query.lower()):
        if len(raw) < 3 or raw in _STOPWORDS or raw in seen:
            continue
        seen.add(raw)
        terms.append(raw)
    return tuple(terms)


def _term_overlap_score(text: str, terms: tuple[str, ...]) -> float:
    normalized = text.lower()
    if not terms:
        return 0.0
    matches = sum(1 for term in terms if term in normalized)
    return matches / len(terms)


def _active_project_name_boost(text: str, active_projects: tuple[str, ...]) -> float:
    normalized = text.lower()
    for project in active_projects:
        project_name = _normalize_text(project)
        if project_name and project_name.lower() in normalized:
            return 0.55
    return 0.0


def _recency_boost(value: datetime | None, *, now: datetime) -> float:
    if value is None:
        return 0.0
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    delta_days = max(0.0, (now - value).total_seconds() / 86_400)
    if delta_days <= 1:
        return 0.35
    if delta_days <= 7:
        return 0.22
    if delta_days <= 30:
        return 0.12
    return 0.0


def _dedupe_hits(hits: list[HybridMemoryHit]) -> tuple[HybridMemoryHit, ...]:
    best_by_text: dict[str, HybridMemoryHit] = {}
    for hit in hits:
        key = hit.text.lower()
        existing = best_by_text.get(key)
        if existing is None or hit.score > existing.score:
            best_by_text[key] = hit
    return tuple(
        sorted(
            best_by_text.values(),
            key=lambda hit: (
                -hit.score,
                -(hit.created_at.timestamp() if hit.created_at else 0.0),
            ),
        )
    )


def _contains_cue(text: str, cue: str) -> bool:
    pattern = r"\b" + r"\s+".join(re.escape(part) for part in cue.lower().split()) + r"\b"
    return re.search(pattern, text) is not None


def _cue_polarity(text: str) -> int:
    normalized = text.lower()
    negative = any(_contains_cue(normalized, cue) for cue in _NEGATIVE_CUES)
    positive = any(_contains_cue(normalized, cue) for cue in _POSITIVE_CUES)
    if positive and not negative:
        return 1
    if negative and not positive:
        return -1
    return 0


def _anchor_tokens(text: str) -> set[str]:
    cue_words = {
        token
        for cue in (*_POSITIVE_CUES, *_NEGATIVE_CUES)
        for token in re.findall(r"[a-z0-9]+", cue)
    }
    return {
        token
        for token in re.findall(r"[a-z0-9]+", text.lower())
        if len(token) >= 3 and token not in _STOPWORDS and token not in cue_words
    }


def _contradictory_hits(left: HybridMemoryHit, right: HybridMemoryHit) -> bool:
    if left.bucket != right.bucket or left.bucket == "episode":
        return False
    left_polarity = _cue_polarity(left.text)
    right_polarity = _cue_polarity(right.text)
    if left_polarity == 0 or right_polarity == 0 or left_polarity == right_polarity:
        return False
    return len(_anchor_tokens(left.text) & _anchor_tokens(right.text)) >= 2


def _apply_contradiction_aware_ranking(
    hits: tuple[HybridMemoryHit, ...],
) -> tuple[tuple[HybridMemoryHit, ...], tuple[dict[str, object], ...]]:
    kept: list[HybridMemoryHit] = []
    suppressed: list[dict[str, object]] = []
    for hit in hits:
        winner = next((candidate for candidate in kept if _contradictory_hits(candidate, hit)), None)
        if winner is None:
            kept.append(hit)
            continue
        suppressed.append(
            {
                "reason": "lower_ranked_contradiction",
                "bucket": hit.bucket,
                "suppressed_text": hit.text,
                "suppressed_source": hit.source,
                "winner_text": winner.text,
                "winner_source": winner.source,
            }
        )
    diagnostics = ({
        "ranking_policy": "contradiction_aware_active_only",
        "suppressed_contradiction_count": len(suppressed),
        "suppressed_examples": list(suppressed[:3]),
        "status_filter": "active_only",
        "suppression_reasons": [
            "superseded_status",
            "archived_status",
            "lower_ranked_contradiction",
        ],
    },)
    return tuple(kept), diagnostics


def _render_result(
    hits: tuple[HybridMemoryHit, ...],
    *,
    limit: int,
    degraded: bool,
    diagnostics: tuple[dict[str, object], ...] = (),
) -> HybridMemoryRetrievalResult:
    selected = hits[:limit]
    buckets: dict[str, list[str]] = {}
    lines: list[str] = []
    for hit in selected:
        bucket = buckets.setdefault(hit.bucket, [])
        if hit.text not in bucket:
            bucket.append(hit.text)
        line = f"- [{hit.bucket}] {hit.text}"
        if line not in lines:
            lines.append(line)
    return HybridMemoryRetrievalResult(
        context="\n".join(lines),
        buckets={key: tuple(values) for key, values in buckets.items()},
        degraded=degraded,
        hits=selected,
        diagnostics=diagnostics,
    )


def _degraded_canonical_retrieval_result(
    *,
    reason: str = "canonical_memory_read_unavailable",
) -> HybridMemoryRetrievalResult:
    return HybridMemoryRetrievalResult(
        context="",
        buckets={},
        degraded=True,
        hits=(),
        diagnostics=(
            {
                "reason": reason,
                "status": "degraded_no_learning",
            },
        ),
    )


def _validate_vector_hits(
    raw_hits: object,
) -> tuple[list[dict[str, object]], str | None]:
    """Validate untrusted vector output before it can enter canonical context."""

    if not isinstance(raw_hits, (list, tuple)):
        return [], "canonical_vector_payload_invalid"
    validated: list[dict[str, object]] = []
    for hit in raw_hits:
        if not isinstance(hit, dict):
            return [], "canonical_vector_payload_invalid"
        normalized = dict(hit)
        if "score" in normalized:
            raw_score = normalized["score"]
            if raw_score is None or isinstance(raw_score, bool):
                return [], "canonical_vector_score_invalid"
            try:
                score = float(raw_score)
            except (TypeError, ValueError, OverflowError):
                return [], "canonical_vector_score_invalid"
            if not math.isfinite(score):
                return [], "canonical_vector_score_invalid"
            normalized["score"] = score
        if "text" in normalized and normalized["text"] is not None:
            if not isinstance(normalized["text"], str):
                return [], "canonical_vector_payload_invalid"
        validated.append(normalized)
    return validated, None


async def retrieve_hybrid_memory(
    *,
    query: str,
    active_projects: tuple[str, ...] = (),
    limit: int = 8,
    owner_identity_id: str | None = None,
    trust_principal: object | None = None,
) -> HybridMemoryRetrievalResult:
    """Retrieve canonical memory with a fail-closed database boundary."""

    try:
        return await _retrieve_hybrid_memory(
            query=query,
            active_projects=active_projects,
            limit=limit,
            owner_identity_id=owner_identity_id,
            trust_principal=trust_principal,
        )
    except asyncio.CancelledError:
        raise
    except SQLAlchemyError:
        return _degraded_canonical_retrieval_result()
    except Exception:
        # Provider/index payloads and local adapters are untrusted inputs at
        # this boundary.  Keep the failure visible while preventing malformed
        # data from becoming canonical context.
        logger.exception("Canonical hybrid memory retrieval failed")
        return _degraded_canonical_retrieval_result()


def _fts_match_query(terms: tuple[str, ...]) -> str:
    """Build a safe FTS5 prefix-OR query from sanitized alphanumeric terms."""
    clean = [re.sub(r"[^a-z0-9]", "", term.lower()) for term in terms]
    tokens = [f'"{token}"*' for token in clean if token]
    return " OR ".join(tokens)


async def _search_memories_fts(db, *, terms: tuple[str, ...], limit: int) -> list[Memory] | None:
    match_expr = _fts_match_query(terms)
    if not match_expr:
        return None
    try:
        rows = (
            await db.execute(
                text(
                    "SELECT memory_id FROM memory_fts "
                    "WHERE memory_fts MATCH :query "
                    "ORDER BY bm25(memory_fts) ASC "
                    "LIMIT :limit"
                ),
                {"query": match_expr, "limit": limit},
            )
        ).all()
    except OperationalError:
        return None
    memory_ids = [str(row[0]).strip() for row in rows if row and row[0]]
    if not memory_ids:
        return []
    result = await db.execute(
        select(Memory)
        .where(Memory.status == MemoryStatus.active)
        .where(_canonical_memory_without_tombstone_clause())
        .where(_ordinary_model_memory_clause())
        .where(col(Memory.id).in_(memory_ids))
    )
    by_id = {memory.id: memory for memory in result.scalars().all()}
    return [by_id[mid] for mid in memory_ids if mid in by_id]


async def _resolve_owner_identity_id(
    db,
    explicit_owner_identity_id: str | None,
    trust_principal: object | None = None,
) -> str | None:
    if explicit_owner_identity_id and explicit_owner_identity_id.strip():
        return explicit_owner_identity_id.strip()
    principal = trust_principal if trust_principal is not None else get_current_trust_principal()
    if principal is None:
        return None
    principal_type = getattr(principal, "principal_type", None)
    is_operator = (
        principal_type is PrincipalType.OPERATOR
        if isinstance(principal_type, PrincipalType)
        else str(principal_type or "").lower() == PrincipalType.OPERATOR.value
    )
    if (
        not is_operator
        or not bool(getattr(principal, "authenticated", True))
        or bool(getattr(principal, "revoked", False))
    ):
        return None
    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    if not principal_id:
        return None
    operator_session_id = str(getattr(principal, "operator_session_id", "") or "").strip()
    stmt = (
        select(OperatorSession.operator_identity_id)
        .join(
            OperatorIdentity,
            col(OperatorSession.operator_identity_id) == col(OperatorIdentity.id),
        )
        .where(col(OperatorSession.principal_id) == principal_id)
        .where(col(OperatorSession.revoked_at).is_(None))
        .where(col(OperatorSession.is_bearer_tombstone) == False)  # noqa: E712
        .where(col(OperatorSession.operator_identity_id).is_not(None))
        .where(col(OperatorIdentity.revoked_at).is_(None))
    )
    if operator_session_id:
        stmt = stmt.where(col(OperatorSession.id) == operator_session_id)
    else:
        stmt = stmt.order_by(col(OperatorSession.created_at).desc())
    row = (await db.execute(stmt.limit(1))).first()
    if row and row[0]:
        return str(row[0]).strip()
    return None


async def _retrieve_hybrid_memory(
    *,
    query: str,
    active_projects: tuple[str, ...] = (),
    limit: int = 8,
    owner_identity_id: str | None = None,
    trust_principal: object | None = None,
) -> HybridMemoryRetrievalResult:
    normalized_query = _normalize_text(query)
    try:
        tombstone_reconciliation = await memory_repository.reconcile_memory_tombstones()
    except SQLAlchemyError:
        # A failed local authority check must not fall through to a possibly
        # stale derived index.  Keep the outage explicit and return no memory.
        return HybridMemoryRetrievalResult(
            context="",
            buckets={},
            degraded=True,
            hits=(),
            diagnostics=(
                {
                    "reason": "canonical_tombstone_reconciliation_unavailable",
                    "status": "degraded_no_learning",
                },
            ),
        )
    if tombstone_reconciliation.get("status") != "ready":
        return HybridMemoryRetrievalResult(
            context="",
            buckets={},
            degraded=True,
            hits=(),
            diagnostics=(
                {
                    "reason": "canonical_tombstone_reconciliation_degraded",
                    "status": "degraded_no_learning",
                    "tombstone_reconciliation": tombstone_reconciliation,
                },
            ),
        )
    if not normalized_query:
        return HybridMemoryRetrievalResult(
            context="",
            buckets={},
            degraded=False,
            hits=(),
            diagnostics=(
                {"tombstone_reconciliation": tombstone_reconciliation},
            ),
        )

    terms = _query_terms(normalized_query)
    project_entities = await memory_repository.find_entities_by_names(
        names=active_projects,
        entity_type="project",
    )
    project_entity_ids = tuple(
        dict.fromkeys(entity.id for entity in project_entities.values())
    )
    query_term_patterns = [f"%{term}%" for term in terms]
    now = _now()

    async with get_session() as db:
        memory_text = func.lower(func.coalesce(Memory.summary, "") + " " + func.coalesce(Memory.content, ""))
        episode_text = func.lower(
            func.coalesce(MemoryEpisode.summary, "") + " " + func.coalesce(MemoryEpisode.content, "")
        )

        semantic_memories: list[Memory] = []
        fts_hits = await _search_memories_fts(db, terms=terms, limit=max(limit * 6, 24)) if terms else None
        if fts_hits:
            semantic_memories = [
                memory
                for memory in fts_hits
                if _canonical_memory_deletion_marker(memory) is None
            ]
        else:
            semantic_stmt = (
                select(Memory)
                .where(Memory.status == MemoryStatus.active)
                .where(_canonical_memory_without_tombstone_clause())
                .where(_ordinary_model_memory_clause())
                .order_by(
                    col(Memory.importance).desc(),
                    col(Memory.last_confirmed_at).desc(),
                    col(Memory.created_at).desc(),
                )
                .limit(max(limit * 6, 24))
            )
            if query_term_patterns:
                semantic_stmt = semantic_stmt.where(
                    or_(*[memory_text.like(pattern) for pattern in query_term_patterns])
                )
            semantic_result = await db.execute(semantic_stmt)
            semantic_memories = [
                memory
                for memory in semantic_result.scalars().all()
                if _canonical_memory_deletion_marker(memory) is None
            ]

        fact_hits: list[tuple[MemoryFact, str]] = []
        resolved_owner_id = await _resolve_owner_identity_id(
            db,
            owner_identity_id,
            trust_principal=trust_principal,
        )
        if resolved_owner_id and (query_term_patterns or project_entity_ids):
            fact_text = func.lower(
                func.coalesce(MemoryEntity.canonical_name, "")
                + " "
                + func.coalesce(MemoryFact.predicate, "")
                + " "
                + func.coalesce(MemoryFact.value_text, "")
            )
            fact_predicates = []
            if query_term_patterns:
                fact_predicates.extend(fact_text.like(pattern) for pattern in query_term_patterns)
            if project_entity_ids:
                fact_predicates.append(col(MemoryFact.entity_id).in_(project_entity_ids))
            fact_rows = (
                await db.execute(
                    select(MemoryFact, MemoryEntity.canonical_name)
                    .join(MemoryEntity, col(MemoryFact.entity_id) == col(MemoryEntity.id))
                    .where(col(MemoryFact.owner_identity_id) == resolved_owner_id)
                    .where(col(MemoryFact.status) == "active")
                    .where(or_(*fact_predicates))
                    .order_by(col(MemoryFact.updated_at).desc(), col(MemoryFact.created_at).desc())
                    .limit(max(limit * 3, 12))
                )
            ).all()
            fact_hits = [(fact, str(entity_name or "")) for fact, entity_name in fact_rows]

        linked_memories: list[Memory] = []
        if project_entity_ids:
            linked_stmt = (
                select(Memory)
                .where(Memory.status == MemoryStatus.active)
                .where(_canonical_memory_without_tombstone_clause())
                .where(_ordinary_model_memory_clause())
                .where(col(Memory.project_entity_id).in_(project_entity_ids))
                .order_by(
                    col(Memory.importance).desc(),
                    col(Memory.last_confirmed_at).desc(),
                    col(Memory.created_at).desc(),
                )
                .limit(max(limit * 4, 12))
            )
            linked_result = await db.execute(linked_stmt)
            linked_memories = [
                memory
                for memory in linked_result.scalars().all()
                if _canonical_memory_deletion_marker(memory) is None
            ]

        episode_stmt = (
            select(MemoryEpisode)
            .order_by(
                col(MemoryEpisode.salience).desc(),
                col(MemoryEpisode.observed_at).desc(),
                col(MemoryEpisode.created_at).desc(),
            )
            .limit(max(limit * 6, 24))
        )
        if query_term_patterns:
            episode_stmt = episode_stmt.where(
                or_(*[episode_text.like(pattern) for pattern in query_term_patterns])
            )
        episode_result = await db.execute(episode_stmt)
        episodic_hits = episode_result.scalars().all()

        linked_episodes: list[MemoryEpisode] = []
        if project_entity_ids:
            linked_episode_stmt = (
                select(MemoryEpisode)
                .where(col(MemoryEpisode.project_entity_id).in_(project_entity_ids))
                .order_by(
                    col(MemoryEpisode.salience).desc(),
                    col(MemoryEpisode.observed_at).desc(),
                    col(MemoryEpisode.created_at).desc(),
                )
                .limit(max(limit * 4, 12))
            )
            linked_episode_result = await db.execute(linked_episode_stmt)
            linked_episodes = linked_episode_result.scalars().all()

    vector_hits, vector_degraded = await asyncio.to_thread(
        search_with_status,
        normalized_query,
        max(limit * 2, 8),
    )
    vector_hits, vector_validation_error = _validate_vector_hits(vector_hits)
    if vector_validation_error is not None:
        return _degraded_canonical_retrieval_result(
            reason=vector_validation_error,
        )
    active_vector_ids: set[str] | None = None
    active_vector_texts: dict[str, set[str]] = {}
    vector_hit_ids = tuple(
        str(hit.get("id") or "").strip()
        for hit in vector_hits
        if str(hit.get("id") or "").strip()
    )
    if vector_hit_ids:
        async with get_session() as db:
            active_id_rows = (
                await db.execute(
                    select(Memory.embedding_id, Memory.id, Memory.summary, Memory.content)
                    .where(Memory.status == MemoryStatus.active)
                    .where(_canonical_memory_without_tombstone_clause())
                    .where(_ordinary_model_memory_clause())
                    .where(
                        or_(
                            col(Memory.embedding_id).in_(vector_hit_ids),
                            col(Memory.id).in_(vector_hit_ids),
                        )
                    )
                )
            ).all()
            active_vector_ids = {
                str(value).strip()
                for row in active_id_rows
                for value in row[:2]
                if isinstance(value, str) and value.strip()
            }
            for embedding_id, memory_id, summary, content in active_id_rows:
                for identifier in (embedding_id, memory_id):
                    normalized_identifier = str(identifier or "").strip()
                    if not normalized_identifier:
                        continue
                    allowed_texts = active_vector_texts.setdefault(normalized_identifier, set())
                    for candidate in (summary, content):
                        normalized_candidate = _normalize_text(str(candidate or ""))
                        if normalized_candidate:
                            allowed_texts.add(normalized_candidate)

    combined_hits: list[HybridMemoryHit] = []
    for memory in [*semantic_memories, *linked_memories]:
        text = _memory_hit_text(memory)
        if not text:
            continue
        score = (
            (_term_overlap_score(text, terms) * 3.0)
            + (memory.importance * 1.8)
            + (memory.confidence * 0.4)
            + _recency_boost(memory.last_confirmed_at or memory.created_at, now=now)
        )
        if memory.project_entity_id in project_entity_ids:
            score += 0.7
        score += _active_project_name_boost(text, active_projects)
        combined_hits.append(
            HybridMemoryHit(
                text=text,
                bucket=bucket_name_for_kind(memory.kind),
                source="semantic",
                score=score,
                created_at=memory.last_confirmed_at or memory.created_at,
            )
        )

    for fact, entity_name in fact_hits:
        fact_label = _normalize_text(f"{entity_name} ({fact.predicate}): {fact.value_text}")
        if not fact_label:
            continue
        score = (
            (_term_overlap_score(fact_label, terms) * 3.2)
            + 1.6
            + _recency_boost(fact.updated_at or fact.created_at, now=now)
        )
        if fact.entity_id in project_entity_ids:
            score += 0.7
        score += _active_project_name_boost(fact_label, active_projects)
        combined_hits.append(
            HybridMemoryHit(
                text=fact_label,
                bucket="fact",
                source="entity_fact",
                score=score,
                created_at=fact.updated_at or fact.created_at,
            )
        )

    for episode in [*episodic_hits, *linked_episodes]:
        text = _normalize_text(episode.summary or episode.content)
        if not text:
            continue
        score = (
            (_term_overlap_score(f"{episode.summary} {episode.content}", terms) * 3.1)
            + (episode.salience * 1.4)
            + (episode.confidence * 0.4)
            + _recency_boost(episode.observed_at or episode.created_at, now=now)
        )
        if episode.project_entity_id in project_entity_ids:
            score += 0.65
        score += _active_project_name_boost(f"{episode.summary} {episode.content}", active_projects)
        combined_hits.append(
            HybridMemoryHit(
                text=text,
                bucket="episode",
                source="episodic",
                score=score,
                created_at=episode.observed_at or episode.created_at,
            )
        )

    for hit in vector_hits:
        hit_id = str(hit.get("id") or "").strip()
        if not hit_id or active_vector_ids is None or hit_id not in active_vector_ids:
            continue
        text = _normalize_text(str(hit.get("text") or ""))
        if not text:
            continue
        if hit_id:
            allowed_texts = active_vector_texts.get(hit_id)
            if allowed_texts and text not in allowed_texts:
                continue
        distance = float(hit.get("score") or 0.0)
        created_at = None
        raw_created_at = hit.get("created_at")
        if isinstance(raw_created_at, str):
            normalized_created_at = raw_created_at.replace("Z", "+00:00")
            try:
                created_at = datetime.fromisoformat(normalized_created_at)
            except ValueError:
                created_at = None
        elif isinstance(raw_created_at, datetime):
            created_at = raw_created_at
        score = (
            max(0.0, 1.35 - distance)
            + (_term_overlap_score(text, terms) * 1.2)
            + _recency_boost(created_at, now=now)
            + _active_project_name_boost(text, active_projects)
        )
        combined_hits.append(
            HybridMemoryHit(
                text=text,
                bucket=_normalize_text(str(hit.get("category") or "fact")) or "fact",
                source="vector",
                score=score,
                created_at=created_at,
            )
        )

    deduped_hits = _dedupe_hits(combined_hits)
    ranked_hits, diagnostics = _apply_contradiction_aware_ranking(deduped_hits)
    diagnostics = (
        *diagnostics,
        {"tombstone_reconciliation": tombstone_reconciliation},
    )
    return _render_result(
        ranked_hits,
        limit=limit,
        degraded=vector_degraded or tombstone_reconciliation.get("status") == "degraded",
        diagnostics=diagnostics,
    )

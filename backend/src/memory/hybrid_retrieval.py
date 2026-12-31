from __future__ import annotations

import asyncio
import logging
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import column, func, literal_column, or_, table, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlmodel import col, select

from src.approval.runtime import get_current_trust_principal
from src.db.engine import get_session
from src.db.fact_models import MemoryFact
from src.db.models import Memory, MemoryEntity, MemoryEpisode, MemoryStatus, OperatorIdentity, OperatorSession
from src.security.trust_contract import PrincipalType
from src.memory.repository import (
    _canonical_memory_deletion_marker,
    _canonical_memory_without_deletion_marker_clause,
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


_UNICODE_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_CJK_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_MAX_QUERY_TERMS = 24
_RRF_K = 60
_RRF_WEIGHT = 2.5


def _fold_for_overlap(value: str) -> str:
    """Fold Unicode text (case + combining marks) for lexical overlap scoring."""
    decomposed = unicodedata.normalize("NFKD", value)
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return without_marks.casefold()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _query_terms(query: str) -> tuple[str, ...]:
    terms: list[str] = []
    seen: set[str] = set()
    normalized = unicodedata.normalize("NFKC", query)
    for raw in _UNICODE_WORD_RE.findall(normalized):
        term = raw.lower()
        min_len = 2 if _CJK_CHAR_RE.search(term) else 3
        if len(term) < min_len or term in _STOPWORDS or term in seen:
            continue
        seen.add(term)
        terms.append(term)
        if len(terms) >= _MAX_QUERY_TERMS:
            break
    return tuple(terms)


def _term_overlap_score(text_value: str, terms: tuple[str, ...]) -> float:
    normalized = _fold_for_overlap(text_value)
    if not terms:
        return 0.0
    matches = sum(1 for term in terms if _fold_for_overlap(term) in normalized)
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


def _dedupe_hits(
    hits: list[HybridMemoryHit],
    *,
    source_ranks: dict[tuple[str, str], int] | None = None,
) -> tuple[HybridMemoryHit, ...]:
    best_by_text: dict[str, HybridMemoryHit] = {}
    ranks_by_text: dict[str, dict[str, int]] = {}
    for hit in hits:
        key = hit.text.casefold()
        existing = best_by_text.get(key)
        if existing is None or hit.score > existing.score:
            best_by_text[key] = hit
        if source_ranks is not None:
            rank = source_ranks.get((hit.source, key))
            if rank is not None:
                by_source = ranks_by_text.setdefault(key, {})
                prev_rank = by_source.get(hit.source)
                if prev_rank is None or rank < prev_rank:
                    by_source[hit.source] = rank
    fused: list[HybridMemoryHit] = []
    for key, hit in best_by_text.items():
        item_ranks = ranks_by_text.get(key)
        if item_ranks:
            rrf_bonus = sum(_RRF_WEIGHT / (_RRF_K + rank) for rank in item_ranks.values())
            fused.append(
                HybridMemoryHit(
                    text=hit.text,
                    bucket=hit.bucket,
                    source=hit.source,
                    score=hit.score + rrf_bonus,
                    created_at=hit.created_at,
                )
            )
        else:
            fused.append(hit)
    return tuple(
        sorted(
            fused,
            key=lambda hit: (
                -hit.score,
                -(hit.created_at.timestamp() if hit.created_at else 0.0),
                hit.source,
                hit.text.casefold(),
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


def _anchor_tokens(text_value: str) -> set[str]:
    cue_words = {
        _fold_for_overlap(token)
        for cue in (*_POSITIVE_CUES, *_NEGATIVE_CUES)
        for token in _UNICODE_WORD_RE.findall(unicodedata.normalize("NFKC", cue))
    }
    tokens: set[str] = set()
    for raw in _UNICODE_WORD_RE.findall(unicodedata.normalize("NFKC", text_value)):
        folded = _fold_for_overlap(raw)
        min_len = 2 if _CJK_CHAR_RE.search(folded) else 3
        if len(folded) >= min_len and folded not in _STOPWORDS and folded not in cue_words:
            tokens.add(folded)
    return tokens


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
    """Build a safe quoted FTS5 prefix-OR query preserving Unicode tokens."""
    tokens: list[str] = []
    seen: set[str] = set()
    for term in terms:
        for raw in _UNICODE_WORD_RE.findall(unicodedata.normalize("NFKC", term)):
            cleaned = raw.lower().replace('"', '""')
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                tokens.append(f'"{cleaned}"*')
    return " OR ".join(tokens)


async def _search_memories_fts(db, *, terms: tuple[str, ...], limit: int) -> list[Memory] | None:
    if not terms:
        return []
    match_expr = _fts_match_query(terms)
    if not match_expr:
        return []
    memory_fts = table("memory_fts", column("memory_id"))
    stmt = (
        select(Memory)
        .join(memory_fts, col(Memory.id) == memory_fts.c.memory_id)
        .where(text("memory_fts MATCH :fts_query"))
        .where(Memory.status == MemoryStatus.active)
        .where(_canonical_memory_without_tombstone_clause())
        .where(_canonical_memory_without_deletion_marker_clause())
        .where(_ordinary_model_memory_clause())
        .order_by(literal_column("bm25(memory_fts)").asc(), col(Memory.id).asc())
        .limit(limit)
    )
    try:
        result = await db.execute(stmt, {"fts_query": match_expr})
    except OperationalError:
        return None
    return list(result.scalars().all())


async def _search_facts_fts(
    db,
    *,
    owner_identity_id: str,
    terms: tuple[str, ...],
    limit: int,
) -> list[tuple[MemoryFact, str]] | None:
    if not terms:
        return []
    match_expr = _fts_match_query(terms)
    if not match_expr:
        return []
    try:
        rows = (
            await db.execute(
                text(
                    "SELECT fts.fact_id "
                    "FROM memory_facts_fts AS fts "
                    "JOIN memory_facts AS mf ON mf.fact_id = fts.fact_id "
                    "WHERE memory_facts_fts MATCH :query "
                    "AND mf.owner_identity_id = :owner_id "
                    "AND mf.status = 'active' "
                    "ORDER BY bm25(memory_facts_fts) ASC, fts.fact_id ASC "
                    "LIMIT :limit"
                ),
                {
                    "query": match_expr,
                    "owner_id": owner_identity_id,
                    "limit": limit,
                },
            )
        ).all()
    except OperationalError:
        return None
    fact_ids = [str(row[0]).strip() for row in rows if row and row[0]]
    if not fact_ids:
        return []
    fact_rows = (
        await db.execute(
            select(MemoryFact, MemoryEntity)
            .join(MemoryEntity, col(MemoryFact.entity_id) == col(MemoryEntity.id))
            .where(col(MemoryFact.owner_identity_id) == owner_identity_id)
            .where(col(MemoryFact.status) == "active")
            .where(col(MemoryFact.fact_id).in_(fact_ids))
        )
    ).all()
    from src.memory.entity_wiki import _owner_entity_display_name

    by_id = {
        fact.fact_id: (fact, _owner_entity_display_name(entity, ()))
        for fact, entity in fact_rows
    }
    return [by_id[fid] for fid in fact_ids if fid in by_id]


async def _search_episodes_fts(
    db,
    *,
    terms: tuple[str, ...],
    limit: int,
) -> list[MemoryEpisode] | None:
    if not terms:
        return []
    match_expr = _fts_match_query(terms)
    if not match_expr:
        return []
    try:
        rows = (
            await db.execute(
                text(
                    "SELECT episode_id "
                    "FROM memory_episodes_fts "
                    "WHERE memory_episodes_fts MATCH :query "
                    "ORDER BY bm25(memory_episodes_fts) ASC, episode_id ASC "
                    "LIMIT :limit"
                ),
                {"query": match_expr, "limit": limit},
            )
        ).all()
    except OperationalError:
        return None
    episode_ids = [str(row[0]).strip() for row in rows if row and row[0]]
    if not episode_ids:
        return []
    result = await db.execute(
        select(MemoryEpisode).where(col(MemoryEpisode.id).in_(episode_ids))
    )
    by_id = {episode.id: episode for episode in result.scalars().all()}
    return [by_id[eid] for eid in episode_ids if eid in by_id]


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
    query_term_patterns = [f"%{_escape_like(term)}%" for term in terms]
    now = _now()
    memory_limit = max(limit * 6, 24)
    fact_limit = max(limit * 3, 12)
    episode_limit = max(limit * 6, 24)

    async with get_session() as db:
        memory_text = func.lower(func.coalesce(Memory.summary, "") + " " + func.coalesce(Memory.content, ""))
        episode_text = func.lower(
            func.coalesce(MemoryEpisode.summary, "") + " " + func.coalesce(MemoryEpisode.content, "")
        )

        semantic_memories: list[Memory] = []
        if terms:
            fts_hits = await _search_memories_fts(db, terms=terms, limit=memory_limit)
            if fts_hits is not None:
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
                    .where(or_(*[memory_text.like(pattern, escape="\\") for pattern in query_term_patterns]))
                    .order_by(
                        col(Memory.importance).desc(),
                        col(Memory.last_confirmed_at).desc(),
                        col(Memory.created_at).desc(),
                    )
                    .limit(memory_limit)
                )
                semantic_result = await db.execute(semantic_stmt)
                semantic_memories = [
                    memory
                    for memory in semantic_result.scalars().all()
                    if _canonical_memory_deletion_marker(memory) is None
                ]

        fact_hits: list[tuple[MemoryFact, str]] = []
        fact_query_hits: list[tuple[MemoryFact, str]] = []
        resolved_owner_id = await _resolve_owner_identity_id(
            db,
            owner_identity_id,
            trust_principal=trust_principal,
        )
        if resolved_owner_id:
            seen_fact_ids: set[str] = set()
            if terms:
                fact_fts_hits = await _search_facts_fts(
                    db,
                    owner_identity_id=resolved_owner_id,
                    terms=terms,
                    limit=fact_limit,
                )
                if fact_fts_hits is not None:
                    for fact, entity_name in fact_fts_hits:
                        if fact.fact_id not in seen_fact_ids:
                            seen_fact_ids.add(fact.fact_id)
                            fact_hits.append((fact, entity_name))
                            fact_query_hits.append((fact, entity_name))
                else:
                    from src.memory.entity_wiki import _owner_entity_display_name

                    fact_text = func.lower(
                        func.coalesce(MemoryFact.predicate, "")
                        + " "
                        + func.coalesce(MemoryFact.value_text, "")
                    )
                    fact_rows = (
                        await db.execute(
                            select(MemoryFact, MemoryEntity)
                            .join(MemoryEntity, col(MemoryFact.entity_id) == col(MemoryEntity.id))
                            .where(col(MemoryFact.owner_identity_id) == resolved_owner_id)
                            .where(col(MemoryFact.status) == "active")
                            .where(or_(*[fact_text.like(pattern, escape="\\") for pattern in query_term_patterns]))
                            .order_by(col(MemoryFact.updated_at).desc(), col(MemoryFact.created_at).desc())
                            .limit(fact_limit)
                        )
                    ).all()
                    for fact, entity in fact_rows:
                        if fact.fact_id not in seen_fact_ids:
                            seen_fact_ids.add(fact.fact_id)
                            label = _owner_entity_display_name(entity, ())
                            fact_hits.append((fact, label))
                            fact_query_hits.append((fact, label))
            if project_entity_ids:
                from src.memory.entity_wiki import _owner_entity_display_name

                linked_fact_rows = (
                    await db.execute(
                        select(MemoryFact, MemoryEntity)
                        .join(MemoryEntity, col(MemoryFact.entity_id) == col(MemoryEntity.id))
                        .where(col(MemoryFact.owner_identity_id) == resolved_owner_id)
                        .where(col(MemoryFact.status) == "active")
                        .where(col(MemoryFact.entity_id).in_(project_entity_ids))
                        .order_by(col(MemoryFact.updated_at).desc(), col(MemoryFact.created_at).desc())
                        .limit(fact_limit)
                    )
                ).all()
                for fact, entity in linked_fact_rows:
                    if fact.fact_id not in seen_fact_ids:
                        seen_fact_ids.add(fact.fact_id)
                        fact_hits.append((fact, _owner_entity_display_name(entity, ())))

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

        episodic_hits: list[MemoryEpisode] = []
        if terms:
            episode_fts_hits = await _search_episodes_fts(db, terms=terms, limit=episode_limit)
            if episode_fts_hits is not None:
                episodic_hits = episode_fts_hits
            else:
                episode_stmt = (
                    select(MemoryEpisode)
                    .where(or_(*[episode_text.like(pattern, escape="\\") for pattern in query_term_patterns]))
                    .order_by(
                        col(MemoryEpisode.salience).desc(),
                        col(MemoryEpisode.observed_at).desc(),
                        col(MemoryEpisode.created_at).desc(),
                    )
                    .limit(episode_limit)
                )
                episode_result = await db.execute(episode_stmt)
                episodic_hits = list(episode_result.scalars().all())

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
            linked_episodes = list(linked_episode_result.scalars().all())

    from src.memory.local_onnx_embedder import LocalOnnxIntegrityError

    try:
        vector_hits, vector_degraded = await asyncio.to_thread(
            search_with_status,
            normalized_query,
            max(limit * 2, 8),
        )
    except LocalOnnxIntegrityError as exc:
        return _degraded_canonical_retrieval_result(
            reason=exc.reason_code,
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
    source_ranks: dict[tuple[str, str], int] = {}
    for rank, memory in enumerate(semantic_memories, start=1):
        hit_text = _memory_hit_text(memory)
        if hit_text:
            source_ranks.setdefault(("semantic", hit_text.casefold()), rank)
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

    for rank, (fact, entity_name) in enumerate(fact_query_hits, start=1):
        q_label = _normalize_text(f"{entity_name} ({fact.predicate}): {fact.value_text}")
        if q_label:
            source_ranks.setdefault(("entity_fact", q_label.casefold()), rank)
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

    for rank, episode in enumerate(episodic_hits, start=1):
        ep_text = _normalize_text(episode.summary or episode.content)
        if ep_text:
            source_ranks.setdefault(("episodic", ep_text.casefold()), rank)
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

    for rank, hit in enumerate(vector_hits, start=1):
        hit_id = str(hit.get("id") or "").strip()
        if not hit_id or active_vector_ids is None or hit_id not in active_vector_ids:
            continue
        text = _normalize_text(str(hit.get("text") or ""))
        if not text:
            continue
        if hit_id:
            hit_allowed_texts = active_vector_texts.get(hit_id)
            if hit_allowed_texts and text not in hit_allowed_texts:
                continue
        source_ranks.setdefault(("vector", text.casefold()), rank)
        raw_score = hit.get("score")
        distance = float(raw_score) if isinstance(raw_score, (int, float, str)) else 0.0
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

    deduped_hits = _dedupe_hits(combined_hits, source_ranks=source_ranks)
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

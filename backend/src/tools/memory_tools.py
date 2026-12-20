"""Bounded canonical memory search and fact-proposal tools for chat."""

from __future__ import annotations

import json
import uuid

from smolagents import tool  # type: ignore[import-untyped]

from src.db import engine as db_engine
from src.memory.facts import (
    EXCERPT_MAX,
    EXCERPT_MIN,
    PREDICATES,
    VALUE_MAX,
    FactCandidate,
    FactReviewError,
    propose_fact_in_session,
)
from src.memory.hybrid_retrieval import retrieve_hybrid_memory
from src.tools._personal_ops_auth import (
    ToolOutcomeStatus,
    assert_live_operator_session,
    clamp_int,
    require_operator_context,
    resolve_operator_identity_id,
    run_async,
    safe_utc_iso,
)
from src.work_board.repository import _begin_sqlite_immediate

_MAX_QUERY_CHARS = 500
_MAX_ENTITY_ID_CHARS = 128
_MIN_SEARCH_LIMIT = 1
_MAX_SEARCH_LIMIT = 20
_DEFAULT_SEARCH_LIMIT = 8


async def _search_async(query: str, limit: int) -> str:
    context = require_operator_context("memory_search")
    async with db_engine.get_session() as db:
        await assert_live_operator_session(db, context, "memory_search")
    result = await retrieve_hybrid_memory(
        query=query,
        limit=limit,
        trust_principal=context.principal,
    )
    hits_payload = [
        {
            "bucket": hit.bucket,
            "source": hit.source,
            "score": round(float(hit.score), 4),
            "created_at": safe_utc_iso(hit.created_at) if hit.created_at is not None else None,
            "text": hit.text,
        }
        for hit in result.hits
    ]
    if not hits_payload:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.EMPTY.value,
                "degraded": bool(result.degraded),
                "message": "No matching memories found.",
                "hits": [],
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "degraded": bool(result.degraded),
            "count": len(hits_payload),
            "hits": hits_payload,
        },
        ensure_ascii=False,
    )


async def _propose_fact_async(
    entity_id: str,
    predicate: str,
    value_text: str,
    source_excerpt: str,
    source_message_id: str,
) -> str:
    context = require_operator_context("memory_propose_fact")
    clean_entity_id = entity_id.strip()
    clean_predicate = predicate.strip()
    clean_value = value_text.strip()
    clean_excerpt = source_excerpt.strip()
    clean_message_id = source_message_id.strip()

    if not clean_entity_id or len(clean_entity_id) > _MAX_ENTITY_ID_CHARS:
        return json.dumps(
            {"status": ToolOutcomeStatus.REFUSED.value, "reason": "fact_entity_id_invalid"},
            ensure_ascii=False,
        )
    if clean_predicate not in PREDICATES:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "reason": "fact_predicate_unknown",
                "allowed_predicates": sorted(PREDICATES.keys()),
            },
            ensure_ascii=False,
        )
    if not clean_value or len(clean_value) > VALUE_MAX:
        return json.dumps(
            {"status": ToolOutcomeStatus.REFUSED.value, "reason": "fact_value_invalid"},
            ensure_ascii=False,
        )

    has_message_ref = bool(clean_message_id)
    has_excerpt = bool(clean_excerpt)
    if has_message_ref != has_excerpt:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "reason": "fact_source_pair_required",
                "message": "Provide both source_message_id and source_excerpt, or omit both for an operator proposal.",
            },
            ensure_ascii=False,
        )
    if has_message_ref and (len(clean_excerpt) < EXCERPT_MIN or len(clean_excerpt) > EXCERPT_MAX):
        return json.dumps(
            {"status": ToolOutcomeStatus.REFUSED.value, "reason": "fact_source_excerpt_invalid"},
            ensure_ascii=False,
        )

    candidate = FactCandidate(
        entity_id=clean_entity_id,
        predicate=clean_predicate,
        value_text=clean_value,
        source_kind="conversation_message" if has_message_ref else "operator",
        source_ref=clean_message_id if has_message_ref else f"chat_proposal:{uuid.uuid4().hex}",
        source_excerpt=clean_excerpt if has_message_ref else None,
        extractor="chat_tool",
    )

    async with db_engine.get_session() as db:
        await _begin_sqlite_immediate(db)
        owner_identity_id = await resolve_operator_identity_id(db, context, "memory_propose_fact")
        if owner_identity_id is None:
            return json.dumps(
                {
                    "status": ToolOutcomeStatus.REFUSED.value,
                    "reason": "ownership_proof_required",
                    "message": "An active enrolled operator identity is required to propose entity facts.",
                },
                ensure_ascii=False,
            )
        try:
            proposal = await propose_fact_in_session(db, owner_identity_id, context.principal_id, candidate)
        except FactReviewError as exc:
            return json.dumps(
                {"status": ToolOutcomeStatus.REFUSED.value, "reason": exc.code},
                ensure_ascii=False,
            )
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "proposal_ref": proposal["proposal_ref"],
            "state": proposal["state"],
            "revision": proposal["revision"],
            "memory_status": proposal["memory_status"],
            "replayed": bool(proposal.get("replayed", False)),
            "message": "Fact proposed for operator review in Memory / Codex (not written as canonical yet).",
        },
        ensure_ascii=False,
    )


@tool
def memory_search(query: str, limit: int = _DEFAULT_SEARCH_LIMIT) -> str:
    """Search canonical memory (facts, episodes, and approved memories) using hybrid FTS5 retrieval.

    Args:
        query: Search query text describing what to recall (1-500 characters).
        limit: Maximum number of hits to return (clamped to 1-20, default 8).
    """
    clean_query = str(query or "").strip()
    if not clean_query or len(clean_query) > _MAX_QUERY_CHARS:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "reason": "memory_query_invalid",
                "message": "Provide a non-empty search query up to 500 characters.",
            },
            ensure_ascii=False,
        )
    clamped = clamp_int(
        limit,
        default=_DEFAULT_SEARCH_LIMIT,
        minimum=_MIN_SEARCH_LIMIT,
        maximum=_MAX_SEARCH_LIMIT,
    )
    return run_async(_search_async(clean_query, clamped))


@tool
def memory_propose_fact(
    entity_id: str,
    predicate: str,
    value_text: str,
    source_excerpt: str = "",
    source_message_id: str = "",
) -> str:
    """Propose a sourced entity fact for operator review. Never writes canonical memory silently.

    Args:
        entity_id: Canonical entity id to attach the proposed fact to.
        predicate: One of the allowed predicates (role, located_in, works_on, member_of, prefers, committed_to, note).
        value_text: Proposed fact value text (1-500 characters).
        source_excerpt: Optional verbatim quote from the operator message (required when source_message_id is set).
        source_message_id: Optional operator user-message id backing the proposal.
    """
    return run_async(
        _propose_fact_async(
            str(entity_id or ""),
            str(predicate or ""),
            str(value_text or ""),
            str(source_excerpt or ""),
            str(source_message_id or ""),
        )
    )

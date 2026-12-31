"""Read-only native tools over the owner-scoped Entity Wiki (#1313)."""

from __future__ import annotations

from datetime import timezone
import json
from typing import Any

from smolagents import tool  # type: ignore[import-untyped]

from src.auth.service import AuthenticatedOperator
from src.db import engine as db_engine
from src.memory.entity_wiki import WikiCategory, get_entity_wiki_service
from src.memory.facts import FactReviewError
from src.tools._personal_ops_auth import (
    ToolOutcomeStatus,
    assert_live_operator_session,
    clamp_int,
    require_operator_context,
    run_async,
)

_DEFAULT_WIKI_LIMIT = 10
_MAX_WIKI_LIMIT = 25


def _authenticated_operator_from_session(context: Any, session_row: Any) -> AuthenticatedOperator:
    """Build a verified AuthenticatedOperator from the live OperatorSession row."""
    idle = session_row.idle_expires_at
    absolute = session_row.absolute_expires_at
    if idle is not None and idle.tzinfo is None:
        idle = idle.replace(tzinfo=timezone.utc)
    if absolute is not None and absolute.tzinfo is None:
        absolute = absolute.replace(tzinfo=timezone.utc)
    return AuthenticatedOperator(
        session_id=session_row.id,
        principal=context.principal,
        idle_expires_at=idle,
        absolute_expires_at=absolute,
        operator_identity_id=session_row.operator_identity_id,
        _token_hash=str(session_row.token_hash or ""),
    )


async def wiki_search_async(
    query: str = "",
    category: str = "",
    limit: int = _DEFAULT_WIKI_LIMIT,
) -> str:
    """Search the authenticated operator's owner-scoped Entity Wiki pages (read-only)."""
    context = require_operator_context("wiki_search")
    async with db_engine.get_session() as db:
        session_row = await assert_live_operator_session(db, context, "wiki_search")
        operator = _authenticated_operator_from_session(context, session_row)

    parsed_category: WikiCategory | None = None
    clean_category = str(category or "").strip()
    if clean_category:
        match = next(
            (item for item in WikiCategory if item.value.casefold() == clean_category.casefold()),
            None,
        )
        if match is None:
            allowed = ", ".join(item.value for item in WikiCategory)
            return json.dumps(
                {
                    "status": ToolOutcomeStatus.REFUSED.value,
                    "reason": "invalid_wiki_category",
                    "message": f"category must be one of: {allowed}",
                },
                ensure_ascii=False,
            )
        parsed_category = match

    clamped_limit = clamp_int(
        limit,
        default=_DEFAULT_WIKI_LIMIT,
        minimum=1,
        maximum=_MAX_WIKI_LIMIT,
    )
    try:
        result = await get_entity_wiki_service().list_entities(
            operator,
            category=parsed_category,
            query=str(query or "").strip() or None,
            limit=clamped_limit,
        )
    except FactReviewError as exc:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.UNAVAILABLE.value,
                "reason": exc.code,
                "entities": [],
                "total": 0,
            },
            ensure_ascii=False,
        )
    entities = result.get("entities", [])
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value if entities else ToolOutcomeStatus.EMPTY.value,
            **result,
        },
        ensure_ascii=False,
    )


async def wiki_get_page_async(
    entity_id: str,
    include_history: bool = False,
) -> str:
    """Read one owner-scoped Entity Wiki Markdown page with citations and graph edges."""
    context = require_operator_context("wiki_get_page")
    clean_id = str(entity_id or "").strip()
    if not clean_id:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.REFUSED.value,
                "reason": "entity_id_required",
                "message": "entity_id is required.",
            },
            ensure_ascii=False,
        )
    async with db_engine.get_session() as db:
        session_row = await assert_live_operator_session(db, context, "wiki_get_page")
        operator = _authenticated_operator_from_session(context, session_row)
    try:
        page = await get_entity_wiki_service().get_entity_page(
            operator,
            clean_id,
            include_history=bool(include_history),
        )
    except FactReviewError as exc:
        return json.dumps(
            {
                "status": ToolOutcomeStatus.EMPTY.value if exc.status_code == 404 else ToolOutcomeStatus.UNAVAILABLE.value,
                "reason": exc.code,
                "entity_id": clean_id,
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "status": ToolOutcomeStatus.OK.value,
            "page": page,
        },
        ensure_ascii=False,
    )


@tool
def wiki_search(
    query: str = "",
    category: str = "",
    limit: int = _DEFAULT_WIKI_LIMIT,
) -> str:
    """Search the authenticated operator's owner-scoped Entity Wiki pages (read-only).

    Args:
        query: Optional case-insensitive text filter across entity labels and active facts.
        category: Optional wiki category (People, Projects, Repos, or Decisions).
        limit: Maximum number of entity summaries to return (1-25, default 10).
    """
    return run_async(
        wiki_search_async(
            query=str(query or ""),
            category=str(category or ""),
            limit=limit,
        )
    )


@tool
def wiki_get_page(
    entity_id: str,
    include_history: bool = False,
) -> str:
    """Read one owner-scoped Entity Wiki Markdown page with citations and graph edges (read-only).

    Args:
        entity_id: Exact entity ID returned by wiki_search.
        include_history: Whether to include superseded/retracted fact revision history.
    """
    return run_async(
        wiki_get_page_async(
            entity_id=str(entity_id or ""),
            include_history=bool(include_history),
        )
    )


__all__ = [
    "wiki_get_page",
    "wiki_get_page_async",
    "wiki_search",
    "wiki_search_async",
]

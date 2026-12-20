"""Shared fail-closed operator authentication and async bridge helpers for personal ops tools."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.db.models import OperatorIdentity, OperatorSession
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.utils.clock import get_clock

T = TypeVar("T")


class ToolOutcomeStatus(StrEnum):
    """Structured outcome labels for personal-ops tool responses."""

    OK = "ok"
    EMPTY = "empty"
    UNAVAILABLE = "unavailable"
    REFUSED = "refused"


@dataclass(frozen=True)
class OperatorExecutionContext:
    """Verified operator principal and session binding for a tool invocation."""

    principal: TrustPrincipal
    principal_id: str
    operator_session_id: str


def run_async(coro: Coroutine[Any, Any, T]) -> T:
    """Run an async coroutine from a sync smolagents tool while propagating ContextVars."""
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, coro).result()


def require_operator_context(tool_label: str) -> OperatorExecutionContext:
    """Fail closed unless the current turn holds an active operator CAPABILITY_EXECUTE principal."""
    principal = get_current_trust_principal()
    if principal is None:
        raise PermissionError(f"{tool_label} requires an authenticated operator execution context.")

    principal_type = getattr(principal, "principal_type", None)
    is_operator = (
        principal_type is PrincipalType.OPERATOR
        if isinstance(principal_type, PrincipalType)
        else str(principal_type or "").lower() == PrincipalType.OPERATOR.value
    )
    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    conversation_session = str(get_current_session_id() or "").strip()
    principal_session = str(getattr(principal, "session_id", "") or "").strip()
    operator_session_id = str(getattr(principal, "operator_session_id", "") or "").strip()
    grants = {
        str(getattr(grant, "value", grant))
        for grant in (getattr(principal, "grants", ()) or ())
    }
    if not (
        is_operator
        and bool(getattr(principal, "authenticated", False))
        and not bool(getattr(principal, "revoked", False))
        and principal_id
        and operator_session_id
        and AuthorityGrant.CAPABILITY_EXECUTE.value in grants
    ):
        raise PermissionError(f"{tool_label} requires an active operator principal with capability_execute grant.")
    if principal_session and conversation_session and principal_session != conversation_session:
        raise PermissionError(f"{tool_label} runtime session does not match the authenticated principal.")
    return OperatorExecutionContext(
        principal=principal,
        principal_id=principal_id,
        operator_session_id=operator_session_id,
    )


async def assert_live_operator_session(
    db: AsyncSession,
    context: OperatorExecutionContext,
    tool_label: str,
) -> OperatorSession:
    """Verify the persisted OperatorSession row is live, unreplaced, unrevoked, and unexpired."""
    row = (
        await db.execute(
            select(OperatorSession)
            .where(col(OperatorSession.id) == context.operator_session_id)
            .where(col(OperatorSession.principal_id) == context.principal_id)
            .where(col(OperatorSession.is_bearer_tombstone) == False)  # noqa: E712
            .where(col(OperatorSession.replaced_by_id).is_(None))
            .where(col(OperatorSession.revoked_at).is_(None))
            .limit(1)
        )
    ).scalars().first()
    if row is None:
        raise PermissionError(f"{tool_label} requires a live, unrevoked operator session.")
    now = get_clock().now(timezone.utc)
    idle_exp = aware_utc(row.idle_expires_at)
    abs_exp = aware_utc(row.absolute_expires_at)
    if idle_exp is None or abs_exp is None or now >= idle_exp or now >= abs_exp:
        raise PermissionError(f"{tool_label} operator session has expired.")
    return row


async def resolve_operator_identity_id(
    db: AsyncSession,
    context: OperatorExecutionContext,
    tool_label: str,
) -> str | None:
    """Resolve the live enrolled OperatorIdentity id bound to the verified live operator session."""
    session_row = await assert_live_operator_session(db, context, tool_label)
    if not session_row.operator_identity_id:
        return None
    identity = (
        await db.execute(
            select(OperatorIdentity.id)
            .where(col(OperatorIdentity.id) == session_row.operator_identity_id)
            .where(col(OperatorIdentity.revoked_at).is_(None))
            .limit(1)
        )
    ).first()
    if not identity or not identity[0]:
        return None
    return str(identity[0]).strip() or None


def aware_utc(value: datetime | None) -> datetime | None:
    """Normalize SQLite naive/aware timestamps to UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def safe_utc_iso(value: datetime | None) -> str:
    """Format a datetime as an ISO-8601 UTC string, or 'unknown' when absent."""
    normalized = aware_utc(value)
    if normalized is None:
        return "unknown"
    return normalized.isoformat().replace("+00:00", "Z")


def clamp_int(raw: Any, *, default: int, minimum: int, maximum: int) -> int:
    """Safely parse and clamp a caller-supplied integer bound."""
    if isinstance(raw, bool):
        return default
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(parsed, maximum))

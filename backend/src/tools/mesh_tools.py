"""Read-only device mesh inventory tool for chat."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TypeVar

from smolagents import tool  # type: ignore[import-untyped]
from sqlmodel import col, select

from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.auth.service import AuthenticatedOperator, local_root_marker_valid
from src.db import engine as db_engine
from src.db.models import OperatorIdentity, OperatorSession
from src.nodes.mesh import build_device_mesh
from src.security.trust_contract import AuthorityGrant, PrincipalType
from src.utils.clock import get_clock

T = TypeVar("T")


@dataclass(frozen=True)
class _VerifiedOperator:
    operator: AuthenticatedOperator


def _run(coro: Coroutine[Any, Any, T]) -> T:
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, asyncio.run, coro).result()


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _require_operator() -> _VerifiedOperator:
    principal = get_current_trust_principal()
    if principal is None:
        raise PermissionError("device_mesh_list requires an authenticated operator execution context.")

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
        raise PermissionError(
            "device_mesh_list requires an active operator principal with capability_execute grant."
        )
    if not principal_session or not conversation_session or principal_session != conversation_session:
        raise PermissionError(
            "device_mesh_list runtime session does not match the authenticated principal."
        )

    async def _load_live_session() -> _VerifiedOperator:
        now = get_clock().now(timezone.utc)
        async with db_engine.get_session() as db:
            row = (
                await db.execute(
                    select(OperatorSession)
                    .where(col(OperatorSession.id) == operator_session_id)
                    .where(col(OperatorSession.principal_id) == principal_id)
                    .where(col(OperatorSession.is_bearer_tombstone) == False)  # noqa: E712
                    .where(col(OperatorSession.replaced_by_id).is_(None))
                    .where(col(OperatorSession.revoked_at).is_(None))
                    .limit(1)
                )
            ).scalars().first()
            identity = None
            if row is not None and row.operator_identity_id:
                identity = (
                    await db.execute(
                        select(OperatorIdentity)
                        .where(col(OperatorIdentity.id) == row.operator_identity_id)
                        .where(col(OperatorIdentity.revoked_at).is_(None))
                        .limit(1)
                    )
                ).scalars().first()
        if row is None or not local_root_marker_valid(row.token_hash):
            raise PermissionError("device_mesh_list requires a live, unrevoked operator session.")
        if identity is None:
            raise PermissionError("device_mesh_list requires a live, unrevoked operator identity.")
        idle_exp = _aware_utc(row.idle_expires_at)
        abs_exp = _aware_utc(row.absolute_expires_at)
        if idle_exp is None or abs_exp is None or now >= idle_exp or now >= abs_exp:
            raise PermissionError("device_mesh_list operator session has expired.")
        operator = AuthenticatedOperator(
            session_id=operator_session_id,
            principal=principal,
            idle_expires_at=idle_exp,
            absolute_expires_at=abs_exp,
            operator_identity_id=row.operator_identity_id,
        )
        return _VerifiedOperator(operator=operator)

    return _run(_load_live_session())


@tool
def device_mesh_list() -> str:
    """List the operator's paired devices, liveness status, platform, and advertised MCP servers.

    Read-only. Never returns credentials, tokens, or vault references.
    """
    verified = _require_operator()
    snapshot = build_device_mesh(verified.operator)
    return json.dumps(snapshot.to_dict(), ensure_ascii=False)

"""Read-only Guardian routine, source-watch, and governed-schedule tools for chat."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import json
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, TypeVar

from smolagents import tool  # type: ignore[import-untyped]
from sqlalchemy import select as sa_select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.auth.service import local_root_marker_valid
from src.db import engine as db_engine
from src.db.models import (
    GovernedScheduleBinding,
    GovernedScheduleOccurrence,
    GuardianRoutine,
    GuardianSourceWatch,
    OperatorSession,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.utils.clock import get_clock

T = TypeVar("T")

_DEFAULT_LIST_LIMIT = 20
_MIN_LIST_LIMIT = 1
_MAX_LIST_LIMIT = 50


class _ToolStatus(StrEnum):
    OK = "ok"
    EMPTY = "empty"


@dataclass(frozen=True)
class _OperatorContext:
    principal: TrustPrincipal
    principal_id: str
    operator_session_id: str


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


def _safe_utc_iso(value: datetime | None) -> str | None:
    normalized = _aware_utc(value)
    if normalized is None:
        return None
    return normalized.isoformat().replace("+00:00", "Z")


def _clamp_int(raw: Any, *, default: int = _DEFAULT_LIST_LIMIT) -> int:
    if isinstance(raw, bool):
        return default
    try:
        parsed = int(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(_MIN_LIST_LIMIT, min(parsed, _MAX_LIST_LIMIT))


def _require_operator_context(tool_label: str) -> _OperatorContext:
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
    if not principal_session or not conversation_session or principal_session != conversation_session:
        raise PermissionError(f"{tool_label} runtime session does not match the authenticated principal.")
    return _OperatorContext(
        principal=principal,
        principal_id=principal_id,
        operator_session_id=operator_session_id,
    )


async def _assert_live_operator_session(
    db: AsyncSession,
    context: _OperatorContext,
    tool_label: str,
) -> None:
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
    if row is None or not local_root_marker_valid(row.token_hash):
        raise PermissionError(f"{tool_label} requires a live, unrevoked operator session.")
    now = get_clock().now(timezone.utc)
    idle_exp = _aware_utc(row.idle_expires_at)
    abs_exp = _aware_utc(row.absolute_expires_at)
    if idle_exp is None or abs_exp is None or now >= idle_exp or now >= abs_exp:
        raise PermissionError(f"{tool_label} operator session has expired.")


async def _list_routines_async(limit: int) -> str:
    context = _require_operator_context("routine_list")
    async with db_engine.get_session() as db:
        await _assert_live_operator_session(db, context, "routine_list")
        rows = (
            await db.execute(
                sa_select(
                    col(GuardianRoutine.id),
                    col(GuardianRoutine.name),
                    col(GuardianRoutine.state),
                    col(GuardianRoutine.revision),
                    col(GuardianRoutine.current_version),
                    col(GuardianRoutine.updated_at),
                )
                .where(
                    col(GuardianRoutine.owner_principal_id) == context.principal_id,
                    col(GuardianRoutine.owner_session_id) == context.operator_session_id,
                )
                .order_by(col(GuardianRoutine.updated_at).desc(), col(GuardianRoutine.id).desc())
                .limit(limit)
            )
        ).all()

    if not rows:
        return json.dumps(
            {
                "status": _ToolStatus.EMPTY.value,
                "provider_contact": False,
                "routines": [],
                "message": "No guardian routines found. Open Quest Log -> Routines to manage automations.",
            },
            ensure_ascii=False,
        )

    routines = [
        {
            "id": row[0],
            "name": row[1],
            "state": row[2],
            "revision": row[3],
            "current_version": row[4],
            "updated_at": _safe_utc_iso(row[5]),
        }
        for row in rows
    ]
    return json.dumps(
        {
            "status": _ToolStatus.OK.value,
            "provider_contact": False,
            "count": len(routines),
            "routines": routines,
        },
        ensure_ascii=False,
    )


async def _list_source_watches_async(limit: int) -> str:
    context = _require_operator_context("source_watch_list")
    async with db_engine.get_session() as db:
        await _assert_live_operator_session(db, context, "source_watch_list")
        rows = (
            await db.execute(
                sa_select(
                    col(GuardianSourceWatch.id),
                    col(GuardianSourceWatch.goal_id),
                    col(GuardianSourceWatch.state),
                    col(GuardianSourceWatch.capability_id),
                    col(GuardianSourceWatch.plan_revision),
                    col(GuardianSourceWatch.write_mode),
                    col(GuardianSourceWatch.last_status),
                    col(GuardianSourceWatch.last_error_code),
                    col(GuardianSourceWatch.active_job_id),
                    col(GuardianSourceWatch.updated_at),
                )
                .where(
                    col(GuardianSourceWatch.owner_principal_id) == context.principal_id,
                    col(GuardianSourceWatch.owner_session_id) == context.operator_session_id,
                )
                .order_by(col(GuardianSourceWatch.updated_at).desc(), col(GuardianSourceWatch.id).desc())
                .limit(limit)
            )
        ).all()

    if not rows:
        return json.dumps(
            {
                "status": _ToolStatus.EMPTY.value,
                "provider_contact": False,
                "watches": [],
                "message": "No source watches configured. Open Quest Log -> Routines to review watches.",
            },
            ensure_ascii=False,
        )

    watches = [
        {
            "id": row[0],
            "goal_id": row[1],
            "state": row[2],
            "capability_id": row[3],
            "plan_revision": row[4],
            "write_mode": row[5],
            "last_status": row[6],
            "last_error_code": row[7],
            "active_job_id": row[8],
            "updated_at": _safe_utc_iso(row[9]),
        }
        for row in rows
    ]
    return json.dumps(
        {
            "status": _ToolStatus.OK.value,
            "provider_contact": False,
            "count": len(watches),
            "watches": watches,
        },
        ensure_ascii=False,
    )


async def _list_governed_schedules_async(limit: int) -> str:
    context = _require_operator_context("governed_schedule_list")
    async with db_engine.get_session() as db:
        await _assert_live_operator_session(db, context, "governed_schedule_list")
        rows = (
            await db.execute(
                sa_select(
                    col(GovernedScheduleBinding.binding_id),
                    col(GovernedScheduleBinding.capability_id),
                    col(GovernedScheduleBinding.action_type),
                    col(GovernedScheduleBinding.goal_id),
                    col(GovernedScheduleBinding.state),
                    col(GovernedScheduleBinding.binding_revision),
                    col(GovernedScheduleBinding.cadence_kind),
                    col(GovernedScheduleBinding.timezone),
                    col(GovernedScheduleBinding.daily_hour),
                    col(GovernedScheduleBinding.daily_minute),
                    col(GovernedScheduleBinding.expires_at),
                    col(GovernedScheduleBinding.last_slot_utc),
                )
                .where(
                    col(GovernedScheduleBinding.owner_principal_id) == context.principal_id,
                    col(GovernedScheduleBinding.owner_session_id) == context.operator_session_id,
                )
                .order_by(col(GovernedScheduleBinding.created_at).desc(), col(GovernedScheduleBinding.binding_id).desc())
                .limit(limit)
            )
        ).all()

        latest_state_by_binding: dict[str, str] = {}
        if rows:
            binding_ids = [row[0] for row in rows]
            occ_rows = (
                await db.execute(
                    sa_select(
                        col(GovernedScheduleOccurrence.binding_id),
                        col(GovernedScheduleOccurrence.state),
                    )
                    .where(col(GovernedScheduleOccurrence.binding_id).in_(binding_ids))
                    .order_by(
                        col(GovernedScheduleOccurrence.updated_at).desc(),
                        col(GovernedScheduleOccurrence.occurrence_id).desc(),
                    )
                )
            ).all()
            for binding_id, occ_state in occ_rows:
                latest_state_by_binding.setdefault(str(binding_id), str(occ_state))

    if not rows:
        return json.dumps(
            {
                "status": _ToolStatus.EMPTY.value,
                "provider_contact": False,
                "bindings": [],
                "message": "No governed schedules found. Open Quest Log -> Routines to inspect schedules.",
            },
            ensure_ascii=False,
        )

    bindings = [
        {
            "binding_id": row[0],
            "capability_id": row[1],
            "action_type": row[2],
            "goal_id": row[3],
            "state": row[4],
            "binding_revision": row[5],
            "cadence": {
                "kind": row[6],
                "timezone": row[7],
                "daily_hour": row[8],
                "daily_minute": row[9],
            },
            "expires_at": _safe_utc_iso(row[10]),
            "last_slot_utc": _safe_utc_iso(row[11]),
            "latest_occurrence_status": latest_state_by_binding.get(str(row[0])),
        }
        for row in rows
    ]
    return json.dumps(
        {
            "status": _ToolStatus.OK.value,
            "provider_contact": False,
            "count": len(bindings),
            "bindings": bindings,
        },
        ensure_ascii=False,
    )


@tool
def routine_list(limit: int = _DEFAULT_LIST_LIMIT) -> str:
    """List the operator's Guardian routines and current lifecycle states (read-only).

    Args:
        limit: Maximum number of routines to return (clamped to 1-50, default 20).
    """
    return _run(_list_routines_async(_clamp_int(limit)))


@tool
def source_watch_list(limit: int = _DEFAULT_LIST_LIMIT) -> str:
    """List the operator's Guardian source watches and latest run status (read-only, zero external contact).

    Args:
        limit: Maximum number of watches to return (clamped to 1-50, default 20).
    """
    return _run(_list_source_watches_async(_clamp_int(limit)))


@tool
def governed_schedule_list(limit: int = _DEFAULT_LIST_LIMIT) -> str:
    """List the operator's governed schedule bindings and latest occurrence status (read-only).

    Args:
        limit: Maximum number of schedule bindings to return (clamped to 1-50, default 20).
    """
    return _run(_list_governed_schedules_async(_clamp_int(limit)))

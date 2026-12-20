"""Read-only screen artifact and document build inspection tools for chat."""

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
from urllib.parse import quote

from smolagents import tool  # type: ignore[import-untyped]
from sqlalchemy import select as sa_select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from src.approval.runtime import get_current_session_id, get_current_trust_principal
from src.auth.service import local_root_marker_valid
from src.db import engine as db_engine
from src.db.models import OperatorSession, ScreenObservation, WorkBoardInputArtifact
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.utils.clock import get_clock
from src.work_board.document_build_storage import (
    CAPABILITY as DOCUMENT_BUILD_CAPABILITY,
    metadata as document_build_metadata,
    projection as document_build_projection,
)
from src.work_board.input_artifacts import _metadata_digest
from src.work_board.pipelines import root_binding
from src.work_board.repository import BoardError

T = TypeVar("T")

_DEFAULT_SCREEN_LIMIT = 10
_DEFAULT_BUILD_LIMIT = 20
_MIN_LIMIT = 1
_MAX_LIMIT = 50
_ALLOWED_PROVIDERS = frozenset({"screenshot_folder", "paired_edge"})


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


def _clamp_int(raw: Any, *, default: int) -> int:
    if isinstance(raw, bool):
        return default
    try:
        parsed = int(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(_MIN_LIMIT, min(parsed, _MAX_LIMIT))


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
        raise PermissionError(
            f"{tool_label} requires an active operator principal with capability_execute grant."
        )
    if not principal_session or not conversation_session or principal_session != conversation_session:
        raise PermissionError(
            f"{tool_label} runtime session does not match the authenticated principal."
        )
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


def _parse_capture_artifacts_meta(details_json: str | None) -> dict[str, Any] | None:
    if not details_json:
        return None
    try:
        details = json.loads(details_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(details, list):
        return None
    for entry in details:
        if isinstance(entry, str) and entry.startswith("capture_artifacts:"):
            try:
                payload = json.loads(entry.removeprefix("capture_artifacts:"))
            except json.JSONDecodeError:
                return None
            if not isinstance(payload, dict):
                return None
            provider = str(payload.get("provider") or "").strip()
            if provider and provider not in _ALLOWED_PROVIDERS:
                return None
            return payload
    return None


async def _list_screen_artifacts_async(limit: int) -> str:
    context = _require_operator_context("screen_artifact_list")
    async with db_engine.get_session() as db:
        await _assert_live_operator_session(db, context, "screen_artifact_list")
        rows = (
            await db.execute(
                sa_select(
                    col(ScreenObservation.id),
                    col(ScreenObservation.timestamp),
                    col(ScreenObservation.app_name),
                    col(ScreenObservation.window_title),
                    col(ScreenObservation.activity_type),
                    col(ScreenObservation.project),
                    col(ScreenObservation.summary),
                    col(ScreenObservation.details_json),
                )
                .where(col(ScreenObservation.details_json).contains("capture_artifacts:"))
                .order_by(col(ScreenObservation.timestamp).desc())
                .limit(limit * 2)
            )
        ).all()

    items: list[dict[str, Any]] = []
    for obs_id, ts, app_name, window_title, activity_type, project, summary, details_json in rows:
        meta = _parse_capture_artifacts_meta(details_json)
        if meta is None:
            continue
        provider = str(meta.get("provider") or "").strip() or None
        image_available = provider == "paired_edge" or bool(meta.get("image_path"))
        encoded_id = quote(str(obs_id), safe="")
        # Never expose raw filesystem paths (image_path, analysis_path, screenshot_folder).
        items.append(
            {
                "observation_id": obs_id,
                "timestamp": _safe_utc_iso(ts),
                "app": app_name,
                "window_title": window_title,
                "activity": activity_type,
                "project": project,
                "summary": summary,
                "provider": provider,
                "image_available": image_available,
                "image_url": f"/api/observer/screen-artifacts/{encoded_id}/image",
                "analysis_url": f"/api/observer/screen-artifacts/{encoded_id}/analysis",
            }
        )
        if len(items) >= limit:
            break

    return json.dumps(
        {
            "status": _ToolStatus.OK.value if items else _ToolStatus.EMPTY.value,
            "count": len(items),
            "items": items,
        },
        ensure_ascii=False,
    )


async def _list_document_builds_async(limit: int) -> str:
    context = _require_operator_context("document_build_list")
    async with db_engine.get_session() as db:
        await _assert_live_operator_session(db, context, "document_build_list")
        rows = list(
            (
                await db.scalars(
                    select(WorkBoardInputArtifact)
                    .where(
                        col(WorkBoardInputArtifact.owner_principal_id) == context.principal_id,
                        col(WorkBoardInputArtifact.owner_session_id) == context.operator_session_id,
                        col(WorkBoardInputArtifact.capability_id) == DOCUMENT_BUILD_CAPABILITY,
                        col(WorkBoardInputArtifact.document_reserved_bytes) > 0,
                    )
                    .order_by(
                        col(WorkBoardInputArtifact.created_at).desc(),
                        col(WorkBoardInputArtifact.artifact_id).desc(),
                    )
                    .limit(limit)
                )
            ).all()
        )

    builds: list[dict[str, Any]] = []
    skipped_unverified = 0
    expected_root = dict(root_binding())
    for row in rows:
        try:
            meta = document_build_metadata(row)
            if meta.get("root") != expected_root or row.metadata_digest != _metadata_digest(row):
                skipped_unverified += 1
                continue
            projected = document_build_projection(row, meta)
        except (BoardError, ValueError, KeyError, TypeError):
            skipped_unverified += 1
            continue
        builds.append(
            {
                "build_id": projected["build_id"],
                "state": projected["state"],
                "goal_id": projected["goal_id"],
                "task_id": projected["task_id"],
                "quota_reserved_bytes": projected["quota_reserved_bytes"],
                "original_deadline": projected["original_deadline"],
                "reason_code": projected["reason_code"],
                "no_learning": True,
            }
        )

    payload: dict[str, Any] = {
        "status": _ToolStatus.OK.value if builds else _ToolStatus.EMPTY.value,
        "count": len(builds),
        "builds": builds,
    }
    if skipped_unverified:
        payload["skipped_unverified"] = skipped_unverified
    return json.dumps(payload, ensure_ascii=False)


@tool
def screen_artifact_list(limit: int = _DEFAULT_SCREEN_LIMIT) -> str:
    """List recent preserved screen capture artifacts without exposing host filesystem paths.

    Args:
        limit: Maximum number of screen artifacts to return (1-50, default 10).
    """
    bounded = _clamp_int(limit, default=_DEFAULT_SCREEN_LIMIT)
    return _run(_list_screen_artifacts_async(bounded))


@tool
def document_build_list(limit: int = _DEFAULT_BUILD_LIMIT) -> str:
    """List the signed-in operator's private document build records and their states.

    Args:
        limit: Maximum number of document builds to return (1-50, default 20).
    """
    bounded = _clamp_int(limit, default=_DEFAULT_BUILD_LIMIT)
    return _run(_list_document_builds_async(bounded))

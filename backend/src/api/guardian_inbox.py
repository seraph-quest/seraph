"""Authenticated API for the durable guardian inbox."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import ConfigDict, Field
from pydantic import BaseModel as PydanticBaseModel

from src.auth.service import AuthFailure, AuthenticatedOperator
from src.coach.checkin_delivery import CockpitHandoff
from src.coach.checkins import CheckinKind
from src.guardian import inbox as inbox_service


router = APIRouter(prefix="/guardian/inbox")

from src.guardian.programme_digest import FindingAction, NotificationPreference


async def _programme_call(http_request, method, **kwargs):
    from src.guardian import programme_digest
    from src.guardian.goal_programmes import GoalProgrammeError
    from src.work_board.repository import BoardError
    try:
        return await getattr(programme_digest, method)(operator=_operator(http_request), **kwargs)
    except AuthFailure as exc:
        raise HTTPException(status_code=401, detail={"code": exc.code}) from None
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code}) from None
    except GoalProgrammeError as exc:
        raise HTTPException(status_code=404 if exc.code == "programme_finding_not_found" else 409,
            detail={"code": exc.code, "recovery": "Review current programme, sources and operator authority."}) from None


# Static paths precede the existing opaque item route.
@router.get("/programme-digests")
async def programme_digests(request: Request):
    return await _programme_call(request, "list_digests")


@router.post("/programme-findings/{finding_id}/actions")
async def programme_finding_action(finding_id: str, body: FindingAction, request: Request):
    return await _programme_call(request, "action", identifier=finding_id, request=body)


@router.post("/programme-notifications")
async def programme_notifications(body: NotificationPreference, request: Request):
    return await _programme_call(request, "preferences", request=body)


class CheckinClaimRequest(PydanticBaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: CheckinKind | None = None
    day: date | None = None


class CheckinFinishRequest(PydanticBaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: CheckinKind
    day: date
    receipt: str = Field(min_length=1, max_length=128)
    outcome: CockpitHandoff


def _raise_coach_http_error(exc: Exception) -> None:
    from src.coach.journal import CoachImportConflict, CoachJournalAccessDenied
    from src.runtime_plugins.capability_seams import CapabilityUnavailable

    if isinstance(exc, CapabilityUnavailable):
        raise HTTPException(status_code=503, detail={"code": "coach_unavailable"}) from exc
    if isinstance(exc, AuthFailure):
        raise HTTPException(status_code=401, detail={"code": exc.code}) from exc
    if isinstance(exc, CoachJournalAccessDenied):
        raise HTTPException(status_code=403, detail={"code": str(exc) or "coach_access_denied"}) from exc
    if isinstance(exc, CoachImportConflict):
        raise HTTPException(status_code=409, detail={"code": str(exc) or "coach_conflict"}) from exc
    raise exc


@router.get("/attention")
async def get_attention_projection(
    request: Request,
    limit: int = Query(default=50, ge=1, le=50),
) -> dict[str, Any]:
    from src.guardian.attention import build_attention_projection

    operator = _operator(request)
    return await build_attention_projection(operator=operator, limit=limit)


@router.post("/checkins/claim")
async def claim_due_checkin(
    request: Request,
    body: CheckinClaimRequest | None = None,
) -> dict[str, Any]:
    from src.coach.journal import CoachImportConflict, CoachJournalAccessDenied
    from src.runtime_plugins.coach_seam import coach_seam
    from src.runtime_plugins.capability_seams import CapabilityUnavailable

    operator = _operator(request)
    try:
        claim = await coach_seam.journal().reserve_held_checkin(
            operator,
            kind=body.kind if body is not None else None,
            day=body.day if body is not None else None,
        )
    except (CapabilityUnavailable, AuthFailure, CoachJournalAccessDenied, CoachImportConflict) as exc:
        _raise_coach_http_error(exc)
    if claim is None:
        return {"claim": None}
    return {
        "claim": {
            "kind": claim.kind.value,
            "day": claim.day.isoformat(),
            "receipt": claim.receipt,
        }
    }


@router.post("/checkins/finish")
async def finish_due_checkin(body: CheckinFinishRequest, request: Request) -> dict[str, Any]:
    from src.coach.journal import CoachImportConflict, CoachJournalAccessDenied
    from src.runtime_plugins.coach_seam import coach_seam
    from src.runtime_plugins.capability_seams import CapabilityUnavailable

    operator = _operator(request)
    try:
        settled = await coach_seam.journal().finish_cockpit_checkin_receipt(
            operator,
            kind=body.kind,
            day=body.day,
            receipt=body.receipt,
            outcome=body.outcome,
        )
    except (CapabilityUnavailable, AuthFailure, CoachJournalAccessDenied, CoachImportConflict) as exc:
        _raise_coach_http_error(exc)
    return {"settled": settled}


class GuardianInboxActionRequest(PydanticBaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Literal["accept_followup", "snooze", "dismiss"]
    expected_revision: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=256)
    until: datetime | None = None
    reason: str | None = Field(default=None, max_length=500)


def _operator(request: Request) -> AuthenticatedOperator:
    operator = getattr(request.state, "operator", None)
    principal = getattr(operator, "principal", None)
    principal_id = str(getattr(principal, "principal_id", "") or "").strip()
    session_id = str(getattr(operator, "session_id", "") or "").strip()
    if not isinstance(operator, AuthenticatedOperator) or not principal_id or not session_id:
        raise HTTPException(status_code=401, detail={"code": "authentication_required"})
    if (
        not bool(getattr(principal, "authenticated", False))
        or bool(getattr(principal, "revoked", False))
        or str(getattr(principal, "session_id", "") or "") != session_id
        or str(getattr(principal, "operator_session_id", "") or "") != session_id
    ):
        raise HTTPException(status_code=401, detail={"code": "session_unavailable"})
    return operator


def _raise_inbox_error(exc: inbox_service.InboxError) -> None:
    detail: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.recovery_action:
        detail["recovery_action"] = exc.recovery_action
    if exc.current_revision is not None:
        detail["current_revision"] = exc.current_revision
    if exc.state:
        detail["state"] = exc.state
    raise HTTPException(status_code=exc.status_code, detail=detail) from exc


@router.get("")
async def list_guardian_inbox(
    request: Request,
    limit: int = Query(default=50, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=512),
) -> dict[str, Any]:
    operator = _operator(request)
    try:
        return await inbox_service.list_owned_items(
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
            limit=limit,
            cursor=cursor,
            operator=operator,
        )
    except inbox_service.InboxError as exc:
        _raise_inbox_error(exc)


@router.get("/{item_id}")
async def get_guardian_inbox_item(item_id: str, request: Request) -> dict[str, Any]:
    operator = _operator(request)
    try:
        return await inbox_service.get_owned_item(
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
            item_id=item_id,
            operator=operator,
        )
    except inbox_service.InboxError as exc:
        _raise_inbox_error(exc)


@router.post("/{item_id}/actions")
async def apply_guardian_inbox_action(
    item_id: str,
    body: GuardianInboxActionRequest,
    request: Request,
) -> dict[str, Any]:
    operator = _operator(request)
    try:
        return await inbox_service.apply_action(
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
            item_id=item_id,
            action=body.action,
            expected_revision=body.expected_revision,
            idempotency_key=body.idempotency_key,
            until=body.until,
            reason=body.reason,
        )
    except inbox_service.InboxError as exc:
        _raise_inbox_error(exc)


__all__ = ["GuardianInboxActionRequest", "router"]

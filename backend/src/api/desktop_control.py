"""Operator-gated desktop accessibility control API (#1315, #1676)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import NoReturn

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.auth.service import AuthenticatedOperator, require_authenticated_operator
from src.security.trust_contract import AuthorityGrant
from src.desktop_control import (
    DaemonAccessibilityAdapter,
    DesktopActionRequest,
    DesktopApprovalMintRequest,
    DesktopApprovalRequestPayload,
    DesktopControlError,
    DesktopControlService,
    DesktopGrantScope,
    bind_desktop_operator,
    load_or_create_vault_approval_secret,
)
from src.nodes.desktop_rpc_relay import desktop_rpc_relay

router = APIRouter()

_service_holder: DesktopControlService | None = None


def get_desktop_control_service() -> DesktopControlService:
    """Return the process desktop control service backed by the vault HMAC secret and P6 daemon bridge."""
    global _service_holder
    if _service_holder is None:
        ledger_path = (
            Path(settings.workspace_dir).expanduser().resolve()
            / "desktop_control"
            / "desktop_control_ledger.sqlite3"
        )
        _service_holder = DesktopControlService(
            ledger_path=ledger_path,
            secret_provider=load_or_create_vault_approval_secret,
            adapter=DaemonAccessibilityAdapter(rpc_caller=desktop_rpc_relay.call),
        )
    return _service_holder


def set_desktop_control_service(service: DesktopControlService | None) -> None:
    global _service_holder
    _service_holder = service


def _raise_http(exc: DesktopControlError) -> NoReturn:
    raise HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code.value, "message": exc.message},
    ) from exc


class DesktopToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class DesktopGrantsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grants: list[DesktopGrantScope] = Field(max_length=32)


class DesktopReadTreeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")


def _require_desktop_operator(request: Request) -> AuthenticatedOperator:
    return require_authenticated_operator(
        request,
        required_grant=AuthorityGrant.CAPABILITY_EXECUTE.value,
    )


@router.get("/desktop-control/status")
async def get_status(request: Request, response: Response):
    operator = _require_desktop_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    with bind_desktop_operator(operator):
        st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.post("/desktop-control/toggle")
async def post_toggle(request: Request, response: Response, body: DesktopToggleRequest):
    operator = _require_desktop_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    with bind_desktop_operator(operator):
        try:
            svc.toggle(operator.principal.principal_id, enabled=body.enabled)
        except DesktopControlError as exc:
            _raise_http(exc)
        st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.put("/desktop-control/grants")
async def put_grants(request: Request, response: Response, body: DesktopGrantsRequest):
    operator = _require_desktop_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    with bind_desktop_operator(operator):
        try:
            svc.set_grants(operator.principal.principal_id, body.grants)
        except DesktopControlError as exc:
            _raise_http(exc)
        st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.post("/desktop-control/revoke")
async def post_revoke(request: Request, response: Response):
    # Emergency stop remains reachable by any authenticated operator (even without execute grant).
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    with bind_desktop_operator(operator):
        svc.revoke(operator.principal.principal_id)
        st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.post("/desktop-control/reset")
async def post_reset(request: Request, response: Response):
    operator = _require_desktop_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    with bind_desktop_operator(operator):
        try:
            svc.reset_lane(operator.principal.principal_id)
        except DesktopControlError as exc:
            _raise_http(exc)
        st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.post("/desktop-control/approvals/request")
async def post_request_approval(
    request: Request,
    response: Response,
    body: DesktopApprovalRequestPayload,
):
    operator = _require_desktop_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    try:
        return await svc.request_approval(
            owner_principal_id=operator.principal.principal_id,
            operator_session_id=operator.session_id,
            req=body,
        )
    except DesktopControlError as exc:
        _raise_http(exc)


@router.post("/desktop-control/approvals/mint")
async def post_mint_approval(
    request: Request,
    response: Response,
    body: DesktopApprovalMintRequest,
):
    operator = _require_desktop_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    try:
        minted = await svc.mint_approval_token(
            owner_principal_id=operator.principal.principal_id,
            operator_session_id=operator.session_id,
            req=body,
        )
        return minted.model_dump(mode="json")
    except DesktopControlError as exc:
        _raise_http(exc)


@router.post("/desktop-control/read-tree")
async def post_read_tree(request: Request, response: Response, body: DesktopReadTreeRequest):
    operator = _require_desktop_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    with bind_desktop_operator(operator):
        try:
            tree = await svc.read_tree(operator.principal.principal_id, body.app_id)
            return tree.model_dump(mode="json")
        except DesktopControlError as exc:
            _raise_http(exc)


@router.post("/desktop-control/act")
async def post_act(request: Request, response: Response, body: DesktopActionRequest):
    operator = _require_desktop_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    with bind_desktop_operator(operator):
        try:
            entry = await svc.act(operator.principal.principal_id, body)
            return entry.model_dump(mode="json")
        except DesktopControlError as exc:
            _raise_http(exc)


@router.get("/desktop-control/ledger")
async def get_ledger(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
):
    operator = _require_desktop_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    entries = await asyncio.to_thread(svc.list_ledger, operator.principal.principal_id, limit=limit)
    return {"entries": [e.model_dump(mode="json") for e in entries]}

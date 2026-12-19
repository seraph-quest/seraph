"""Operator-gated desktop accessibility control API (#1315)."""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.auth.service import require_authenticated_operator
from src.desktop_control import (
    DesktopActionRequest,
    DesktopControlError,
    DesktopControlService,
    DesktopGrantScope,
)

router = APIRouter()

_service_holder: DesktopControlService | None = None


def get_desktop_control_service() -> DesktopControlService:
    """Return the process desktop control service (fail-closed placeholder secret until vault/approval wiring)."""
    global _service_holder
    if _service_holder is None:
        ledger_path = (
            Path(settings.workspace_dir).expanduser().resolve()
            / "desktop_control"
            / "desktop_control_ledger.sqlite3"
        )
        # Ephemeral per-process secret intentionally exposes NO token-minting route in this slice.
        # Real mutating actions remain unmintable until wired to src/approval/ + vault storage.
        _service_holder = DesktopControlService(
            ledger_path=ledger_path,
            approval_secret=secrets.token_bytes(32),
        )
    return _service_holder


def set_desktop_control_service(service: DesktopControlService | None) -> None:
    global _service_holder
    _service_holder = service


def _raise_http(exc: DesktopControlError) -> None:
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


@router.get("/desktop-control/status")
async def get_status(request: Request, response: Response):
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.post("/desktop-control/toggle")
async def post_toggle(request: Request, response: Response, body: DesktopToggleRequest):
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    try:
        svc.toggle(operator.principal.principal_id, enabled=body.enabled)
    except DesktopControlError as exc:
        _raise_http(exc)
    st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.put("/desktop-control/grants")
async def put_grants(request: Request, response: Response, body: DesktopGrantsRequest):
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    try:
        svc.set_grants(operator.principal.principal_id, body.grants)
    except DesktopControlError as exc:
        _raise_http(exc)
    st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.post("/desktop-control/revoke")
async def post_revoke(request: Request, response: Response):
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    svc.revoke(operator.principal.principal_id)
    st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.post("/desktop-control/reset")
async def post_reset(request: Request, response: Response):
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    try:
        svc.reset_lane(operator.principal.principal_id)
    except DesktopControlError as exc:
        _raise_http(exc)
    st = await asyncio.to_thread(svc.status, operator.principal.principal_id)
    return st.model_dump(mode="json")


@router.post("/desktop-control/read-tree")
async def post_read_tree(request: Request, response: Response, body: DesktopReadTreeRequest):
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    try:
        tree = await svc.read_tree(operator.principal.principal_id, body.app_id)
        return tree.model_dump(mode="json")
    except DesktopControlError as exc:
        _raise_http(exc)


@router.post("/desktop-control/act")
async def post_act(request: Request, response: Response, body: DesktopActionRequest):
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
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
    operator = require_authenticated_operator(request)
    response.headers["Cache-Control"] = "no-store"
    svc = get_desktop_control_service()
    entries = await asyncio.to_thread(svc.list_ledger, operator.principal.principal_id, limit=limit)
    return {"entries": [e.model_dump(mode="json") for e in entries]}

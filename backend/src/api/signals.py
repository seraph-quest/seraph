"""Operator-authenticated API for unified `inbox_capture` signals and daily research dossiers."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.api.capabilities import _require_authenticated_capability_operator
from src.workflows.blueprint_engine import BlueprintRunReceipt
from src.workflows.proactive_research import (
    DailyResearchDossier,
    InboxCaptureItem,
    InboxCaptureRequest,
    InboxCaptureStore,
    ProactiveResearchError,
    build_and_persist_daily_dossier,
    list_persisted_dossiers,
)


router = APIRouter()


class InboxCaptureResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item: InboxCaptureItem


class InboxCaptureListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[InboxCaptureItem]
    total: int = Field(ge=0)


class BuildResearchDossierRequest(BaseModel):
    """Deterministic daily Work + Research dossier build request (zero live LLM calls)."""

    model_config = ConfigDict(extra="forbid")

    dossier_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    title: str | None = Field(default=None, min_length=1, max_length=240)
    blueprint_receipts: list[BlueprintRunReceipt] = Field(default_factory=list, max_length=50)
    include_inbox_captures: bool = True
    max_captures: int = Field(default=50, ge=1, le=200)


class DailyResearchDossierResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dossier: DailyResearchDossier


class DailyResearchDossierListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dossiers: list[DailyResearchDossier]


def _capture_store() -> InboxCaptureStore:
    return InboxCaptureStore(workspace_dir=settings.workspace_dir)


@router.post("/signals/capture", response_model=InboxCaptureResponse)
async def capture_inbox_signal(
    req: InboxCaptureRequest,
    request: Request,
    response: Response,
) -> InboxCaptureResponse:
    _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        item = _capture_store().append(req)
        return InboxCaptureResponse(item=item)
    except ProactiveResearchError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.get("/signals/captures", response_model=InboxCaptureListResponse)
async def list_inbox_captures(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
) -> InboxCaptureListResponse:
    _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        items, total = _capture_store().list_captures(limit=limit)
        return InboxCaptureListResponse(items=items, total=total)
    except ProactiveResearchError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.post("/signals/dossiers/build", response_model=DailyResearchDossierResponse)
async def build_research_dossier(
    req: BuildResearchDossierRequest,
    request: Request,
    response: Response,
) -> DailyResearchDossierResponse:
    _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        captures: list[InboxCaptureItem] = []
        if req.include_inbox_captures:
            captures, _ = _capture_store().list_captures(limit=req.max_captures)
        dossier = build_and_persist_daily_dossier(
            workspace_dir=settings.workspace_dir,
            dossier_date=req.dossier_date,
            blueprint_receipts=req.blueprint_receipts,
            inbox_captures=captures,
            title=req.title,
            synthesizer=None,
        )
        return DailyResearchDossierResponse(dossier=dossier)
    except ProactiveResearchError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.get("/signals/dossiers", response_model=DailyResearchDossierListResponse)
async def list_research_dossiers(
    request: Request,
    response: Response,
    dossier_date: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
) -> DailyResearchDossierListResponse:
    _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        dossiers = list_persisted_dossiers(
            workspace_dir=settings.workspace_dir,
            dossier_date=dossier_date,
            limit=limit,
        )
        return DailyResearchDossierListResponse(dossiers=dossiers)
    except ProactiveResearchError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


__all__ = [
    "BuildResearchDossierRequest",
    "DailyResearchDossierListResponse",
    "DailyResearchDossierResponse",
    "InboxCaptureListResponse",
    "InboxCaptureResponse",
    "router",
]

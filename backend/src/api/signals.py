"""Operator-authenticated API for unified `inbox_capture` signals and daily research dossiers."""

from __future__ import annotations

from datetime import date
import hashlib
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from config.settings import settings
from src.api.capabilities import _require_authenticated_capability_operator
from src.workflows.blueprint_engine import (
    BlueprintEngineError,
    BlueprintInstance,
    BlueprintRunReceipt,
    BlueprintTemplate,
)
from src.workflows.proactive_research import (
    DailyResearchDossier,
    FailedBlueprintInstance,
    InboxCaptureItem,
    InboxCaptureRequest,
    InboxCaptureStore,
    ProactiveResearchError,
    TelegramDossierDeliveryStatus,
    TelegramDossierNotificationReceipt,
    build_and_persist_daily_dossier,
    build_research_blueprint_engine,
    list_persisted_dossiers,
    read_dossier_markdown,
    run_enabled_research_blueprints_and_build_dossier_async,
    send_dossier_telegram_summary,
)
from src.workflows.research_source_collectors import SourceCollectionReceipt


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

    @field_validator("dossier_date")
    @classmethod
    def _validate_calendar_date(cls, value: str | None) -> str | None:
        if value is None:
            return None
        date.fromisoformat(value)
        return value


class DailyResearchDossierResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dossier: DailyResearchDossier


class DailyResearchDossierListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dossiers: list[DailyResearchDossier]


class RunDailyResearchDossierRequest(BaseModel):
    """Run enabled research blueprints (zero LLM) and build/persist the daily dossier."""

    model_config = ConfigDict(extra="forbid")

    dossier_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    title: str | None = Field(default=None, min_length=1, max_length=240)
    include_inbox_captures: bool = True
    max_captures: int = Field(default=50, ge=1, le=200)
    notify_telegram: bool = True

    @field_validator("dossier_date")
    @classmethod
    def _validate_calendar_date(cls, value: str | None) -> str | None:
        if value is None:
            return None
        date.fromisoformat(value)
        return value


class RunDailyResearchDossierResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dossier: DailyResearchDossier
    markdown: str
    evaluated_instance_count: int = Field(ge=0)
    skipped_instance_count: int = Field(ge=0)
    failed_instances: list[FailedBlueprintInstance] = Field(default_factory=list)
    source_receipts: list[SourceCollectionReceipt] = Field(default_factory=list)
    telegram: TelegramDossierNotificationReceipt


class DossierMarkdownResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dossier_id: str
    markdown: str


class SignalBlueprintTemplatesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    templates: list[BlueprintTemplate]


class SignalBlueprintInstancesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instances: list[BlueprintInstance]


class SignalBlueprintUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    template_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=160)
    input_values: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class SignalBlueprintToggleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class SignalBlueprintInstanceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance: BlueprintInstance


def _capture_store() -> InboxCaptureStore:
    return InboxCaptureStore(workspace_dir=settings.workspace_dir)


@router.post("/signals/capture", response_model=InboxCaptureResponse)
async def capture_inbox_signal(
    req: InboxCaptureRequest,
    request: Request,
    response: Response,
) -> InboxCaptureResponse:
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        item = _capture_store().append(req, owner_principal_id=operator.principal.principal_id)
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
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        items, total = _capture_store().list_captures(
            limit=limit,
            owner_principal_id=operator.principal.principal_id,
        )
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
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        captures: list[InboxCaptureItem] = []
        if req.include_inbox_captures:
            captures, _ = _capture_store().list_captures(
                limit=req.max_captures,
                owner_principal_id=operator.principal.principal_id,
            )
        dossier = build_and_persist_daily_dossier(
            workspace_dir=settings.workspace_dir,
            dossier_date=req.dossier_date,
            blueprint_receipts=req.blueprint_receipts,
            inbox_captures=captures,
            title=req.title,
            synthesizer=None,
            owner_principal_id=operator.principal.principal_id,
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
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        dossiers = list_persisted_dossiers(
            workspace_dir=settings.workspace_dir,
            dossier_date=dossier_date,
            limit=limit,
            owner_principal_id=operator.principal.principal_id,
        )
        return DailyResearchDossierListResponse(dossiers=dossiers)
    except ProactiveResearchError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.post("/signals/dossiers/run-daily", response_model=RunDailyResearchDossierResponse)
async def run_daily_research_dossier(
    req: RunDailyResearchDossierRequest,
    request: Request,
    response: Response,
) -> RunDailyResearchDossierResponse:
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        run_result = await run_enabled_research_blueprints_and_build_dossier_async(
            workspace_dir=settings.workspace_dir,
            dossier_date=req.dossier_date,
            title=req.title,
            include_inbox_captures=req.include_inbox_captures,
            max_captures=req.max_captures,
            owner_principal_id=operator.principal.principal_id,
        )
        if req.notify_telegram:
            telegram_receipt = await send_dossier_telegram_summary(
                run_result.dossier,
                workspace_dir=settings.workspace_dir,
                expected_owner_principal_id=operator.principal.principal_id,
            )
        else:
            owner_hash = hashlib.sha256(operator.principal.principal_id.encode("utf-8")).hexdigest()[:16]
            telegram_receipt = TelegramDossierNotificationReceipt(
                status=TelegramDossierDeliveryStatus.SKIPPED_DISABLED,
                dossier_date=run_result.dossier.dossier_date,
                dossier_id=run_result.dossier.dossier_id,
                idempotency_key=f"research-dossier-daily:{owner_hash}:{run_result.dossier.dossier_date}",
                reason="notify_telegram_false",
            )
        return RunDailyResearchDossierResponse(
            dossier=run_result.dossier,
            markdown=run_result.markdown,
            evaluated_instance_count=run_result.evaluated_instance_count,
            skipped_instance_count=run_result.skipped_instance_count,
            failed_instances=run_result.failed_instances,
            source_receipts=run_result.source_receipts,
            telegram=telegram_receipt,
        )
    except (ProactiveResearchError, BlueprintEngineError) as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.get("/signals/dossiers/{dossier_id}/markdown", response_model=DossierMarkdownResponse)
async def get_research_dossier_markdown(
    dossier_id: str,
    request: Request,
    response: Response,
) -> DossierMarkdownResponse:
    operator = _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        markdown = read_dossier_markdown(
            dossier_id=dossier_id,
            workspace_dir=settings.workspace_dir,
            owner_principal_id=operator.principal.principal_id,
        )
        return DossierMarkdownResponse(dossier_id=dossier_id, markdown=markdown)
    except ProactiveResearchError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.get("/signals/blueprints/templates", response_model=SignalBlueprintTemplatesResponse)
async def list_signal_blueprint_templates(
    request: Request,
    response: Response,
) -> SignalBlueprintTemplatesResponse:
    _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        engine = build_research_blueprint_engine(workspace_dir=settings.workspace_dir)
        return SignalBlueprintTemplatesResponse(templates=engine.list_templates())
    except BlueprintEngineError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.get("/signals/blueprints", response_model=SignalBlueprintInstancesResponse)
async def list_signal_blueprint_instances(
    request: Request,
    response: Response,
) -> SignalBlueprintInstancesResponse:
    _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        engine = build_research_blueprint_engine(workspace_dir=settings.workspace_dir)
        return SignalBlueprintInstancesResponse(instances=engine.list_instances())
    except BlueprintEngineError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.post("/signals/blueprints", response_model=SignalBlueprintInstanceResponse)
async def upsert_signal_blueprint_instance(
    req: SignalBlueprintUpsertRequest,
    request: Request,
    response: Response,
) -> SignalBlueprintInstanceResponse:
    _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        engine = build_research_blueprint_engine(workspace_dir=settings.workspace_dir)
        instance = engine.upsert_instance(
            instance_id=req.instance_id,
            template_id=req.template_id,
            name=req.name,
            input_values=req.input_values,
            enabled=req.enabled,
        )
        return SignalBlueprintInstanceResponse(instance=instance)
    except BlueprintEngineError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.patch("/signals/blueprints/{instance_id}", response_model=SignalBlueprintInstanceResponse)
async def toggle_signal_blueprint_instance(
    instance_id: str,
    req: SignalBlueprintToggleRequest,
    request: Request,
    response: Response,
) -> SignalBlueprintInstanceResponse:
    _require_authenticated_capability_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        engine = build_research_blueprint_engine(workspace_dir=settings.workspace_dir)
        existing = engine.get_instance(instance_id)
        if existing is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "blueprint_instance_not_found", "message": f"Blueprint instance '{instance_id}' not found."},
            )
        updated = engine.upsert_instance(
            instance_id=existing.instance_id,
            template_id=existing.template_id,
            name=existing.name,
            input_values=existing.input_values,
            enabled=req.enabled,
        )
        return SignalBlueprintInstanceResponse(instance=updated)
    except BlueprintEngineError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


__all__ = [
    "BuildResearchDossierRequest",
    "DailyResearchDossierListResponse",
    "DailyResearchDossierResponse",
    "DossierMarkdownResponse",
    "InboxCaptureListResponse",
    "InboxCaptureResponse",
    "RunDailyResearchDossierRequest",
    "RunDailyResearchDossierResponse",
    "SignalBlueprintInstanceResponse",
    "SignalBlueprintInstancesResponse",
    "SignalBlueprintTemplatesResponse",
    "SignalBlueprintToggleRequest",
    "SignalBlueprintUpsertRequest",
    "router",
]

"""Operator-authenticated API for deterministic SignalAdapter / ChangePredicate Blueprints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from config.settings import settings
from src.api.capabilities import _require_authenticated_capability_operator
from src.workflows.blueprint_engine import (
    BlueprintEngine,
    BlueprintEngineError,
    BlueprintInstance,
    BlueprintRunReceipt,
    BlueprintTemplate,
)


router = APIRouter()


class BlueprintInstanceUpsertRequest(BaseModel):
    """Create or update a blueprint instance with HA-style `!input` bindings."""

    model_config = ConfigDict(extra="forbid")

    instance_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    template_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=160)
    input_values: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class BlueprintEvaluateRequest(BaseModel):
    """Deterministic signal evaluation request (zero live LLM calls)."""

    model_config = ConfigDict(extra="forbid")

    signal_payload: dict[str, Any] | list[dict[str, Any]] | str | None = None
    dry_run: bool = False


class BlueprintTemplatesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    templates: list[BlueprintTemplate]


class BlueprintInstancesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instances: list[BlueprintInstance]


class BlueprintInstanceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance: BlueprintInstance


def _engine() -> BlueprintEngine:
    return BlueprintEngine(workspace_dir=settings.workspace_dir)


@router.get("/blueprints/templates", response_model=BlueprintTemplatesResponse)
async def list_blueprint_templates(request: Request) -> BlueprintTemplatesResponse:
    _require_authenticated_capability_operator(request)
    return BlueprintTemplatesResponse(templates=_engine().list_templates())


@router.get("/blueprints/instances", response_model=BlueprintInstancesResponse)
async def list_blueprint_instances(request: Request) -> BlueprintInstancesResponse:
    _require_authenticated_capability_operator(request)
    return BlueprintInstancesResponse(instances=_engine().list_instances())


@router.post("/blueprints/instances", response_model=BlueprintInstanceResponse)
async def upsert_blueprint_instance(
    req: BlueprintInstanceUpsertRequest,
    request: Request,
) -> BlueprintInstanceResponse:
    _require_authenticated_capability_operator(request)
    try:
        instance = _engine().upsert_instance(
            instance_id=req.instance_id,
            template_id=req.template_id,
            name=req.name,
            input_values=req.input_values,
            enabled=req.enabled,
        )
        return BlueprintInstanceResponse(instance=instance)
    except BlueprintEngineError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


@router.post("/blueprints/instances/{instance_id}/evaluate", response_model=BlueprintRunReceipt)
async def evaluate_blueprint_instance(
    instance_id: str,
    req: BlueprintEvaluateRequest,
    request: Request,
) -> BlueprintRunReceipt:
    _require_authenticated_capability_operator(request)
    try:
        return _engine().run_blueprint(
            instance_id,
            signal_payload=req.signal_payload,
            synthesizer=None,
            dry_run=req.dry_run,
        )
    except BlueprintEngineError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc


__all__ = [
    "BlueprintEvaluateRequest",
    "BlueprintInstanceResponse",
    "BlueprintInstancesResponse",
    "BlueprintInstanceUpsertRequest",
    "BlueprintTemplatesResponse",
    "router",
]

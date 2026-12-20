"""Authenticated operator API for ADR-040 D2 opt-in local model packs and ``local_onnx`` bundles."""

from __future__ import annotations

import asyncio
from typing import Any, NoReturn
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from src.audit.repository import audit_repository
from src.auth.cancellation import RuntimeRevokedError, assert_runtime_not_revoked
from src.auth.service import AuthenticatedOperator, require_authenticated_operator
from src.model_fabric.local_model_pack import (
    LocalModelPackError,
    LocalModelPackErrorCode,
    LocalModelPackStatusView,
    LocalOnnxBundleStatusView,
    LocalPacksInventoryResponse,
    local_model_pack_manager,
)
from src.security.trust_contract import AuthorityGrant
from src.tools.policy import get_current_tool_policy_mode

router = APIRouter()
_NO_STORE_HEADERS: dict[str, str] = {"Cache-Control": "no-store"}


class LocalAssetInstallRequest(BaseModel):
    """Explicit operator opt-in consent payload for local asset installation."""

    model_config = ConfigDict(extra="forbid")

    consent_acknowledged: bool = Field(..., strict=True)


class LocalPackStartRequest(BaseModel):
    """Optional loopback port override for launching an installed local model pack."""

    model_config = ConfigDict(extra="forbid")

    port: int | None = Field(default=None, strict=True, ge=1024, le=65535)


def _require_local_pack_operator(request: Request) -> AuthenticatedOperator:
    try:
        operator = require_authenticated_operator(
            request,
            required_grant=AuthorityGrant.CAPABILITY_EXECUTE.value,
        )
    except HTTPException as exc:
        merged_headers = dict(exc.headers or {})
        merged_headers["Cache-Control"] = "no-store"
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.detail,
            headers=merged_headers,
        ) from exc
    try:
        assert_runtime_not_revoked()
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked"},
            headers=_NO_STORE_HEADERS,
        ) from exc
    return operator


def _raise_domain_http(exc: LocalModelPackError) -> NoReturn:
    raise HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code.value, "message": exc.message},
        headers=_NO_STORE_HEADERS,
    ) from exc


def _normalize_onnx_model_id(raw_model_id: str) -> str:
    candidate = unquote(raw_model_id) if "%2f" in raw_model_id.lower() else raw_model_id
    if not candidate or ".." in candidate or "\\" in candidate or any(ord(c) < 32 or ord(c) == 127 for c in candidate):
        raise HTTPException(
            status_code=404,
            detail={
                "code": LocalModelPackErrorCode.UNKNOWN_ONNX_MODEL.value,
                "message": "Invalid or unallowlisted local_onnx model_id",
            },
            headers=_NO_STORE_HEADERS,
        )
    return candidate


async def _audit_local_asset_event(
    *,
    operator: AuthenticatedOperator,
    event_type: str,
    tool_name: str,
    summary: str,
    details: dict[str, Any],
) -> None:
    """Record a secret-free audit row naming only IDs, digests, ports, and principal."""
    await audit_repository.log_event(
        session_id=None,
        actor="user",
        event_type=event_type,
        tool_name=tool_name,
        risk_level="medium",
        policy_mode=get_current_tool_policy_mode(),
        summary=summary,
        details={
            "operator_principal_id": operator.principal.principal_id,
            **details,
        },
    )


@router.get("/model-fabric/local-packs", response_model=LocalPacksInventoryResponse)
async def list_local_model_packs(request: Request, response: Response) -> LocalPacksInventoryResponse:
    """List opt-in local model packs and ``local_onnx`` bundles without probing the network."""
    _require_local_pack_operator(request)
    response.headers["Cache-Control"] = "no-store"
    return await asyncio.to_thread(local_model_pack_manager.list_inventory)


@router.post("/model-fabric/local-packs/{pack_id}/install", response_model=LocalModelPackStatusView)
async def install_local_model_pack(
    pack_id: str,
    body: LocalAssetInstallRequest,
    request: Request,
    response: Response,
) -> LocalModelPackStatusView:
    """Install a reviewed local model pack on explicit operator opt-in consent."""
    operator = _require_local_pack_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        view = await local_model_pack_manager.install_pack(
            pack_id,
            consent_acknowledged=body.consent_acknowledged,
        )
    except LocalModelPackError as exc:
        _raise_domain_http(exc)
    await _audit_local_asset_event(
        operator=operator,
        event_type="local_model_pack_installed",
        tool_name="local_model_pack",
        summary=f"Installed opt-in local model pack {view.pack_id}",
        details={
            "pack_id": view.pack_id,
            "pin_status": view.pin_status.value,
            "status": view.status.value,
            "binary_sha256": view.binary_sha256,
            "model_sha256": view.model_sha256,
        },
    )
    return view


@router.post("/model-fabric/local-packs/{pack_id}/start", response_model=LocalModelPackStatusView)
async def start_local_model_pack(
    pack_id: str,
    request: Request,
    response: Response,
    body: LocalPackStartRequest | None = None,
) -> LocalModelPackStatusView:
    """Start an installed, SHA-256 verified local model pack on ``127.0.0.1``."""
    operator = _require_local_pack_operator(request)
    response.headers["Cache-Control"] = "no-store"
    requested_port = body.port if body is not None else None
    try:
        view = await local_model_pack_manager.start_pack(pack_id, port=requested_port)
    except LocalModelPackError as exc:
        _raise_domain_http(exc)
    await _audit_local_asset_event(
        operator=operator,
        event_type="local_model_pack_started",
        tool_name="local_model_pack",
        summary=f"Started local model pack {view.pack_id} on 127.0.0.1:{view.active_port}",
        details={
            "pack_id": view.pack_id,
            "pin_status": view.pin_status.value,
            "status": view.status.value,
            "port": view.active_port,
            "binary_sha256": view.binary_sha256,
            "model_sha256": view.model_sha256,
        },
    )
    return view


@router.post("/model-fabric/local-packs/{pack_id}/stop", response_model=LocalModelPackStatusView)
async def stop_local_model_pack(
    pack_id: str,
    request: Request,
    response: Response,
) -> LocalModelPackStatusView:
    """Stop and reap a running local model pack child process group."""
    operator = _require_local_pack_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        view = await local_model_pack_manager.stop_pack(pack_id)
    except LocalModelPackError as exc:
        _raise_domain_http(exc)
    await _audit_local_asset_event(
        operator=operator,
        event_type="local_model_pack_stopped",
        tool_name="local_model_pack",
        summary=f"Stopped local model pack {view.pack_id}",
        details={
            "pack_id": view.pack_id,
            "status": view.status.value,
        },
    )
    return view


@router.post("/model-fabric/local-packs/{pack_id}/uninstall", response_model=LocalModelPackStatusView)
async def uninstall_local_model_pack(
    pack_id: str,
    request: Request,
    response: Response,
) -> LocalModelPackStatusView:
    """Stop any running child process and remove staged local model pack artifacts."""
    operator = _require_local_pack_operator(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        view = await local_model_pack_manager.uninstall_pack(pack_id)
    except LocalModelPackError as exc:
        _raise_domain_http(exc)
    await _audit_local_asset_event(
        operator=operator,
        event_type="local_model_pack_uninstalled",
        tool_name="local_model_pack",
        summary=f"Uninstalled local model pack {view.pack_id}",
        details={
            "pack_id": view.pack_id,
            "status": view.status.value,
        },
    )
    return view


@router.post("/model-fabric/local-onnx/{model_id:path}/install", response_model=LocalOnnxBundleStatusView)
async def install_local_onnx_bundle(
    model_id: str,
    body: LocalAssetInstallRequest,
    request: Request,
    response: Response,
) -> LocalOnnxBundleStatusView:
    """Install a SHA-256 verified ``local_onnx`` CPU embedding bundle on explicit opt-in consent."""
    operator = _require_local_pack_operator(request)
    response.headers["Cache-Control"] = "no-store"
    normalized_id = _normalize_onnx_model_id(model_id)
    try:
        view = await local_model_pack_manager.install_onnx(
            normalized_id,
            consent_acknowledged=body.consent_acknowledged,
        )
    except LocalModelPackError as exc:
        _raise_domain_http(exc)
    await _audit_local_asset_event(
        operator=operator,
        event_type="local_onnx_bundle_installed",
        tool_name="local_onnx_bootstrapper",
        summary=f"Installed opt-in local_onnx CPU bundle {view.model_id}",
        details={
            "model_id": view.model_id,
            "bundle_slug": view.bundle_slug,
            "pin_status": view.pin_status.value,
            "status": view.status.value,
            "bundle_sha256": view.bundle_sha256,
            "dimension": view.dimension,
        },
    )
    return view


@router.post("/model-fabric/local-onnx/{model_id:path}/uninstall", response_model=LocalOnnxBundleStatusView)
async def uninstall_local_onnx_bundle(
    model_id: str,
    request: Request,
    response: Response,
) -> LocalOnnxBundleStatusView:
    """Remove a staged ``local_onnx`` CPU embedding bundle."""
    operator = _require_local_pack_operator(request)
    response.headers["Cache-Control"] = "no-store"
    normalized_id = _normalize_onnx_model_id(model_id)
    try:
        view = await local_model_pack_manager.uninstall_onnx(normalized_id)
    except LocalModelPackError as exc:
        _raise_domain_http(exc)
    await _audit_local_asset_event(
        operator=operator,
        event_type="local_onnx_bundle_uninstalled",
        tool_name="local_onnx_bootstrapper",
        summary=f"Uninstalled local_onnx CPU bundle {view.model_id}",
        details={
            "model_id": view.model_id,
            "bundle_slug": view.bundle_slug,
            "status": view.status.value,
        },
    )
    return view

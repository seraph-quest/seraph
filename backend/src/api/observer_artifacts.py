"""Screen artifact readback, reanalysis, and screenshot folder scan routes."""

import json
import mimetypes
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from sqlmodel import col, select

from config.settings import settings
from src.api.observer_models import ScreenshotFolderScanRequest, ScreenshotReanalysisRequest
from src.auth.middleware import _hostname
from src.auth.ownership import require_current_operator_identity
from src.auth.service import AuthFailure, AuthenticatedOperator, LOCAL_ROOT_TOKEN_MARKER, auth_enabled
from src.auth.tailscale_transport import is_tailscale_https_transport
from src.db.engine import get_session
from src.db.models import PairedEdgeArtifact, ScreenObservation
from src.observer.image_metadata import local_image_metadata

router = APIRouter()


def _screen_artifact_root() -> Path:
    screen_analysis_path = Path(settings.workspace_dir).expanduser().resolve() / "screen-analysis-settings.json"
    if screen_analysis_path.exists():
        try:
            payload = json.loads(screen_analysis_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        if isinstance(payload, dict):
            configured = str(payload.get("archive_dir") or "").strip()
            if configured:
                return Path(configured).expanduser().resolve()
    seraph_configured = os.environ.get("SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR", "").strip()
    if seraph_configured:
        return Path(seraph_configured).expanduser().resolve()
    settings_configured = settings.screen_capture_archive_dir.strip()
    if settings_configured:
        return Path(settings_configured).expanduser().resolve()
    return Path("~/Library/Application Support/Seraph/artifacts/screen-captures").expanduser().resolve()


def _require_local_artifact_request(request: Request) -> tuple[str, str]:
    from src.api.observer import _require_authenticated_operator_binding

    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    client_host = request.client.host if request.client is not None else ""
    if client_host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
        raise HTTPException(status_code=403, detail="Screen artifacts are only available from localhost")
    return owner_principal_id, operator_session_id


async def _require_artifact_read_request(request: Request) -> tuple[str, str]:
    """Authorize read-only screen-artifact and EOD report access.

    Loopback requests keep the existing authenticated-operator check. Remote
    reads are allowed only for authenticated Tailscale Serve HTTPS owner
    sessions with a real (non-local-root) credential and a live, enrolled,
    stable operator identity verified against the database.
    """
    from src.api.observer import _require_authenticated_operator_binding

    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    client_host = request.client.host if request.client is not None else ""
    if client_host in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return owner_principal_id, operator_session_id
    operator = getattr(request.state, "operator", None)
    if (
        not auth_enabled()
        or not is_tailscale_https_transport(
            scheme=request.url.scheme,
            host=_hostname(request.headers.get("host", "")),
            peer=client_host,
        )
        or type(operator) is not AuthenticatedOperator
        or not operator._token_hash
        or operator._token_hash == LOCAL_ROOT_TOKEN_MARKER
        or operator.ownership_continuity != "stable"
        or not operator.operator_identity_id
    ):
        raise HTTPException(status_code=403, detail="Screen artifacts are only available from localhost")
    async with get_session() as db:
        try:
            await require_current_operator_identity(db, operator)
        except AuthFailure as exc:
            raise HTTPException(
                status_code=403,
                detail="Screen artifacts are only available from localhost",
            ) from exc
    return owner_principal_id, operator_session_id


def _screen_artifact_path(raw_path: str | None) -> Path:
    return _artifact_path(raw_path, allowed_roots=[_screen_artifact_root()])


def _resolve_artifact_path(raw_path: str | None, *, allowed_roots: list[Path]) -> Path:
    """Resolve a stored artifact path inside the allowed roots; no existence check."""
    if not raw_path:
        raise HTTPException(status_code=404, detail="Screen artifact is missing")
    path = Path(raw_path).expanduser().resolve()
    roots = [root.expanduser().resolve() for root in allowed_roots]
    if not any(path.is_relative_to(root) for root in roots):
        raise HTTPException(status_code=403, detail="Screen artifact is outside the configured archive")
    return path


def _artifact_path(raw_path: str | None, *, allowed_roots: list[Path]) -> Path:
    path = _resolve_artifact_path(raw_path, allowed_roots=allowed_roots)
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Screen artifact file not found")
    return path


def _artifact_path_if_present(raw_path: str | None, *, allowed_roots: list[Path]) -> Path | None:
    """The resolved artifact file, or ``None`` when retention (or anything) removed it.

    A path outside the allowed roots is still refused with 403 before any
    existence check.
    """
    path = _resolve_artifact_path(raw_path, allowed_roots=allowed_roots)
    try:
        return path if path.is_file() else None
    except OSError:
        return None


def _screen_artifact_image_available(artifacts: dict[str, Any]) -> bool:
    if artifacts.get("provider") == "paired_edge":
        return True
    raw_path = str(artifacts.get("image_path") or "")
    if not raw_path:
        return False
    try:
        return _artifact_path_if_present(raw_path, allowed_roots=_artifact_allowed_roots(artifacts)) is not None
    except (HTTPException, OSError, RuntimeError, ValueError):
        # One malformed stored path (``~nouser/...``, a NUL byte) must not
        # break the whole artifact list.
        return False


def _artifact_allowed_roots(artifacts: dict[str, Any]) -> list[Path]:
    roots = [_screen_artifact_root()]
    if artifacts.get("provider") == "screenshot_folder":
        configured_root = str(artifacts.get("screenshot_folder") or "").strip()
        if configured_root:
            roots.append(Path(configured_root).expanduser().resolve())
    return roots


def _screen_capture_artifacts(observation: ScreenObservation) -> dict[str, Any] | None:
    if not observation.details_json:
        return None
    try:
        details = json.loads(observation.details_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(details, list):
        return None
    for item in details:
        if isinstance(item, str) and item.startswith("capture_artifacts:"):
            try:
                payload = json.loads(item.removeprefix("capture_artifacts:"))
            except json.JSONDecodeError:
                return None
            if not isinstance(payload, dict):
                return None
            provider = str(payload.get("provider") or "").strip()
            if provider and provider not in {"screenshot_folder", "paired_edge"}:
                return None
            return payload
    return None


def _screen_observation_details(observation: ScreenObservation) -> list[Any]:
    if not observation.details_json:
        return []
    try:
        details = json.loads(observation.details_json)
    except json.JSONDecodeError:
        return []
    return details if isinstance(details, list) else []


def _screen_artifact_response(observation: ScreenObservation) -> dict[str, Any] | None:
    artifacts = _screen_capture_artifacts(observation)
    if artifacts is None:
        return None
    artifact_links = {
        "id": artifacts.get("id") or artifacts.get("artifact_id") or artifacts.get("readback_id"),
        "created_at": artifacts.get("created_at"),
        "provider": artifacts.get("provider"),
        "image_url": f"/api/observer/screen-artifacts/{observation.id}/image",
        "analysis_url": f"/api/observer/screen-artifacts/{observation.id}/analysis",
        # False when retention or the size cap removed the stored image; the
        # record itself stays readable.
        "image_available": _screen_artifact_image_available(artifacts),
    }
    if artifacts.get("provider") != "screenshot_folder":
        artifact_links["provider_output_url"] = f"/api/observer/screen-artifacts/{observation.id}/provider-output"
    return {
        "observation_id": observation.id,
        "timestamp": observation.timestamp.isoformat(),
        "app": observation.app_name,
        "window_title": observation.window_title,
        "activity": observation.activity_type,
        "project": observation.project,
        "summary": observation.summary,
        "artifacts": artifact_links,
    }


async def _screen_artifact_observation(observation_id: str) -> ScreenObservation:
    async with get_session() as db:
        result = await db.execute(
            select(ScreenObservation).where(col(ScreenObservation.id) == observation_id)
        )
        observation = result.scalar_one_or_none()
    if observation is None or _screen_capture_artifacts(observation) is None:
        raise HTTPException(status_code=404, detail="Screen artifact not found")
    return observation


@router.get("/observer/screen-artifacts")
async def list_screen_artifacts(request: Request, limit: int = 20) -> dict[str, Any]:
    """List recent preserved screen captures with provider-neutral artifact links."""
    await _require_artifact_read_request(request)
    capped_limit = min(max(limit, 1), 100)
    async with get_session() as db:
        result = await db.execute(
            select(ScreenObservation)
            .where(col(ScreenObservation.details_json).contains("capture_artifacts:"))
            .order_by(col(ScreenObservation.timestamp).desc())
            .limit(capped_limit)
        )
        observations = list(result.scalars().all())

    items = [
        payload
        for observation in observations
        if (payload := _screen_artifact_response(observation)) is not None
    ]
    return {
        "archive_dir": str(_screen_artifact_root()),
        "items": items,
    }


@router.get("/observer/screen-artifacts/{observation_id}/image")
async def get_screen_artifact_image(observation_id: str, request: Request) -> Response:
    """Return a preserved screenshot image for local operator inspection."""
    owner_principal_id, _ = await _require_artifact_read_request(request)
    observation = await _screen_artifact_observation(observation_id)
    artifacts = _screen_capture_artifacts(observation) or {}
    if artifacts.get("provider") == "paired_edge":
        artifact_id = str(artifacts.get("artifact_id") or artifacts.get("readback_id") or "")
        async with get_session() as db:
            result = await db.execute(
                select(PairedEdgeArtifact)
                .where(col(PairedEdgeArtifact.artifact_id) == artifact_id)
                .where(col(PairedEdgeArtifact.owner_principal_id) == owner_principal_id)
            )
            artifact = result.scalar_one_or_none()
        if artifact is None:
            raise HTTPException(status_code=404, detail="Paired edge artifact not found")
        return Response(content=artifact.content, media_type=artifact.media_type)
    path = _artifact_path(str(artifacts.get("image_path") or ""), allowed_roots=_artifact_allowed_roots(artifacts))
    return FileResponse(path, media_type=_image_media_type(path))


async def _get_screen_artifact_provider_output(
    observation_id: str,
    request: Request,
) -> PlainTextResponse:
    await _require_artifact_read_request(request)
    observation = await _screen_artifact_observation(observation_id)
    artifacts = _screen_capture_artifacts(observation) or {}
    if artifacts.get("provider") == "paired_edge":
        return PlainTextResponse(
            "Paired edge capture is stored as a server-owned artifact; no provider or model output was requested."
        )
    if artifacts.get("provider") == "screenshot_folder" and not (
        artifacts.get("provider_output_path") or artifacts.get("codex_output_path")
    ):
        return PlainTextResponse(
            "The screenshot folder source only provided the image file. Seraph has no provider output for this capture."
        )
    path = _artifact_path(
        str(artifacts.get("provider_output_path") or artifacts.get("codex_output_path") or ""),
        allowed_roots=_artifact_allowed_roots(artifacts),
    )
    return PlainTextResponse(path.read_text(encoding="utf-8"))


@router.get("/observer/screen-artifacts/{observation_id}/provider-output")
async def get_screen_artifact_provider_output(observation_id: str, request: Request) -> PlainTextResponse:
    """Return redacted inference-provider output for a preserved screenshot."""
    return await _get_screen_artifact_provider_output(observation_id, request)


@router.get("/observer/screen-artifacts/{observation_id}/codex-output", deprecated=True)
async def get_screen_artifact_codex_output(observation_id: str, request: Request) -> PlainTextResponse:
    """Deprecated compatibility alias for older observer clients and artifacts."""
    return await _get_screen_artifact_provider_output(observation_id, request)


@router.get("/observer/screen-artifacts/{observation_id}/analysis")
async def get_screen_artifact_analysis(observation_id: str, request: Request) -> dict[str, Any]:
    """Return the normalized JSON analysis saved beside the preserved screenshot."""
    await _require_artifact_read_request(request)
    observation = await _screen_artifact_observation(observation_id)
    artifacts = _screen_capture_artifacts(observation) or {}
    if artifacts.get("provider") == "paired_edge":
        return {
            "provider": "paired_edge",
            "artifact_id": artifacts.get("artifact_id") or artifacts.get("readback_id"),
            "server_owned": True,
            "summary": observation.summary,
            "analysis": None,
        }
    if artifacts.get("provider") == "screenshot_folder" and not artifacts.get("analysis_path"):
        image_path = _artifact_path_if_present(
            str(artifacts.get("image_path") or ""),
            allowed_roots=_artifact_allowed_roots(artifacts),
        )
        return {
            "provider": artifacts.get("provider") or "screenshot_folder",
            "summary": observation.summary,
            "image_sha256": artifacts.get("image_sha256"),
            "image_available": image_path is not None,
            "analysis": _screenshot_folder_image_analysis(image_path, artifacts, observation),
        }
    path = _artifact_path_if_present(
        str(artifacts.get("analysis_path") or ""), allowed_roots=_artifact_allowed_roots(artifacts)
    )
    if path is None:
        # The saved analysis sidecar was removed (retention, size cap or by
        # hand): the observation row is still readable.
        return {
            "provider": artifacts.get("provider") or None,
            "summary": observation.summary,
            "activity": observation.activity_type,
            "project": observation.project,
            "analysis": None,
            "analysis_available": False,
        }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail="Saved analysis artifact is invalid") from exc
    return payload if isinstance(payload, dict) else {"value": payload}


@router.post("/observer/screen-artifacts/{observation_id}/reanalyze")
async def reanalyze_screen_artifact(
    observation_id: str,
    body: ScreenshotReanalysisRequest,
    request: Request,
) -> dict[str, Any]:
    """Explicitly re-run Seraph semantic analysis for one local screenshot artifact."""
    from src.observer.screenshot_semantic_analysis import (
        ScreenshotSemanticAnalysisError,
        ScreenshotSemanticAnalysisPreemptedError,
        analyze_screenshot_image,
        replace_semantic_analysis_details,
        validate_reanalysis_reason,
    )

    _require_local_artifact_request(request)
    try:
        reanalysis_reason = validate_reanalysis_reason(body.reanalysis_reason)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    observation = await _screen_artifact_observation(observation_id)
    artifacts = _screen_capture_artifacts(observation) or {}
    if artifacts.get("provider") != "screenshot_folder":
        raise HTTPException(status_code=400, detail="Only screenshot-folder artifacts can be reanalyzed here")
    image_path = _artifact_path(
        str(artifacts.get("image_path") or ""),
        allowed_roots=_artifact_allowed_roots(artifacts),
    )

    analysis = None
    error_reason = None
    try:
        analysis = await analyze_screenshot_image(image_path, artifacts)
        if analysis is None:
            error_reason = "provider not configured"
    except ScreenshotSemanticAnalysisPreemptedError as exc:
        # Leave existing observation details untouched so the operator can retry
        # after interactive chat yields the local GPU lane.
        raise HTTPException(
            status_code=503,
            detail={
                "code": exc.reason,
                "error_reason": exc.reason,
                "retryable": True,
            },
        ) from exc
    except ScreenshotSemanticAnalysisError as exc:
        error_reason = str(exc)

    details = replace_semantic_analysis_details(
        _screen_observation_details(observation),
        analysis=analysis,
        error_reason=error_reason,
        reanalysis_reason=reanalysis_reason,
    )
    observation.details_json = json.dumps(details)
    async with get_session() as db:
        db.add(observation)

    return {
        "observation_id": observation.id,
        "image_sha256": artifacts.get("image_sha256"),
        "reanalysis_reason": reanalysis_reason,
        "analysis": _screenshot_folder_image_analysis(image_path, artifacts, observation),
    }


@router.post("/observer/screenshot-folder/scan")
async def scan_screenshot_folder(body: ScreenshotFolderScanRequest, request: Request) -> dict[str, Any]:
    """Scan a local screenshot folder as a Seraph image source."""
    from src.observer.screenshot_folder_source import ScreenshotFolderImageError, scan_screenshot_folder

    _require_local_artifact_request(request)
    root = _screenshot_folder_path(body.screenshot_folder)
    try:
        result = await scan_screenshot_folder(root, limit=body.limit)
    except ScreenshotFolderImageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "screenshot_folder": str(root),
        "scanned": result.scanned,
        "ingested": result.ingested,
        "skipped_duplicates": result.skipped_duplicates,
        "rejected": result.rejected,
    }


def _screenshot_folder_path(configured: str | None = None) -> Path:
    from src.observer.screenshot_folder_source import resolve_screenshot_folder

    return resolve_screenshot_folder(configured)


def _image_media_type(path: Path) -> str:
    media_type, _ = mimetypes.guess_type(path.name)
    if media_type in {"image/png", "image/jpeg"}:
        return media_type
    return "application/octet-stream"


def _screenshot_folder_image_analysis(
    image_path: Path | None,
    artifacts: dict[str, Any],
    observation: ScreenObservation,
) -> dict[str, Any]:
    from src.observer.screenshot_semantic_analysis import (
        semantic_analysis_error_from_details,
        semantic_analysis_from_details,
        semantic_analysis_needs_reanalysis,
        semantic_analysis_status_from_details,
    )

    metadata: dict[str, Any] | None = None
    if image_path is not None:
        try:
            metadata = local_image_metadata(image_path)
        except OSError:
            metadata = None  # removed between the check and the read
    image_available = metadata is not None
    if metadata is None:
        metadata = {key: artifacts.get(key) for key in ("image_bytes", "file_format", "width", "height")}
    details = _screen_observation_details(observation)
    semantic_analysis = semantic_analysis_from_details(details)
    semantic_error = semantic_analysis_error_from_details(details)
    persisted_status = semantic_analysis_status_from_details(details) or {}
    if semantic_analysis_needs_reanalysis(details):
        semantic_status = "needs_reanalysis"
    elif semantic_analysis:
        semantic_status = "succeeded"
    elif str(persisted_status.get("status") or "") == "blocked":
        # A policy/admission denial is a terminal, operator-actionable state
        # for this observation.  The structured error detail is retained for
        # recovery diagnostics, but must not relabel the receipt as a provider
        # failure.
        semantic_status = "blocked"
    elif semantic_error:
        semantic_status = "failed"
    else:
        semantic_status = str(persisted_status.get("status") or "pending")
    return {
        "source": "local_screenshot_folder",
        "analysis_owner": "seraph",
        "semantic_status": semantic_status,
        "semantic_status_detail": persisted_status or None,
        "image_path": str(image_path) if image_path is not None else str(artifacts.get("image_path") or ""),
        "image_available": image_available,
        "image_sha256": artifacts.get("image_sha256"),
        "image_bytes": metadata.get("image_bytes"),
        "file_format": metadata.get("file_format"),
        "width": metadata.get("width"),
        "height": metadata.get("height"),
        "observation_id": observation.id,
        "observation_summary": observation.summary,
        "semantic_analysis": semantic_analysis,
        "semantic_error": semantic_error,
        "report_ready": True,
        "notes": [
            "The screenshot folder source produced only the image file.",
            "Seraph computed this local image analysis from the configured screenshot directory.",
        ]
        + (
            []
            if image_available
            else [
                "The stored image is no longer available: capture retention or the size cap removed it. "
                "Metadata shown is what Seraph recorded when the capture was ingested."
            ]
        ),
    }

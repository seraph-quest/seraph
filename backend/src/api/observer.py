"""Observer API — context state and daemon integration endpoints."""

import contextlib
import json
import logging
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from config.settings import settings
from src.agent.session import session_manager
from src.api.observer_artifacts import (
    _artifact_allowed_roots,
    _artifact_path,
    _artifact_path_if_present,
    _get_screen_artifact_provider_output,
    _image_media_type,
    _require_artifact_read_request,
    _require_local_artifact_request,
    _resolve_artifact_path,
    _screen_artifact_image_available,
    _screen_artifact_observation,
    _screen_artifact_path,
    _screen_artifact_response,
    _screen_artifact_root,
    _screen_capture_artifacts,
    _screen_observation_details,
    _screenshot_folder_image_analysis,
    _screenshot_folder_path,
    get_screen_artifact_analysis,
    get_screen_artifact_codex_output,
    get_screen_artifact_image,
    get_screen_artifact_provider_output,
    list_screen_artifacts,
    reanalyze_screen_artifact,
    router as _artifacts_router,
    scan_screenshot_folder,
)
from src.api.observer_continuity import (
    _build_continuity_recovery_actions,
    _build_continuity_summary,
    _build_continuity_threads,
    _continuation_mode,
    _continuity_surface,
    _continuity_surface_priority,
    _continuity_timestamp,
    _notification_payload,
    _summarize_thread_surfaces,
    _thread_label,
    _timeline_timestamp,
    build_observer_continuity_snapshot as _build_observer_continuity_snapshot_impl,
)
from src.api.observer_models import (
    DaemonStatusResponse,
    InterventionFeedbackRequest,
    InterventionFeedbackResponse,
    LocalCaptureAnalysis,
    LocalCaptureUploadRequest,
    NativeNotificationListResponse,
    NativeNotificationPollResponse,
    NativeNotificationRecoveryResponse,
    NativeNotificationResponse,
    NotificationAckRequest,
    NotificationAckResponse,
    NotificationDismissAllResponse,
    NotificationDismissResponse,
    NotificationDisplayAttemptRequest,
    NotificationDisplayAttemptResponse,
    NotificationFailureRequest,
    NotificationFailureResponse,
    NotificationRecoveryRequest,
    NotificationRecoveryResult,
    ObserverContinuityRecoveryActionResponse,
    ObserverContinuityResponse,
    ObserverContinuitySummaryResponse,
    ObserverContinuityThreadResponse,
    ObserverImportedReachFamilyResponse,
    ObserverImportedReachResponse,
    ObserverImportedReachSummaryResponse,
    ObserverPresenceInventoryResponse,
    ObserverPresenceSummaryResponse,
    ObserverPresenceSurfaceResponse,
    ObserverReachResponse,
    ObserverSourceAdapterInventoryResponse,
    ObserverSourceAdapterResponse,
    ObserverSourceAdapterSummaryResponse,
    QueuedInsightResponse,
    RecentInterventionResponse,
    ScreenContextRequest,
    ScreenObservationData,
    ScreenshotFolderScanRequest,
    ScreenshotReanalysisRequest,
    _ReceiptT,
)
from src.api.observer_presence import (
    _IMPORTED_REACH_FAMILY_DEFS,
    _PRESENCE_CONTRIBUTION_TYPES,
    _browser_provider_follow_up_prompt,
    _browser_provider_surface_detail,
    _browser_provider_surface_repair_hint,
    _extension_contribution_active,
    _node_adapter_follow_up_prompt,
    _node_adapter_surface_detail,
    _node_adapter_surface_repair_hint,
    _observer_imported_reach_payload,
    _observer_source_adapter_payload,
    _presence_surface_allows_follow_up,
    _presence_surface_attention,
    _presence_surface_boundary_pairing_fields,
    _presence_surface_detail,
    _presence_surface_follow_up_prompt,
    _presence_surface_kind,
    _presence_surface_label,
    _presence_surface_ready,
    _presence_surface_repair_hint,
    _presence_surface_status,
    _record_bool,
    _record_mapping,
    _record_string,
)
from src.audit.runtime import READ_PATH_AUDIT_WAIT_MS, log_integration_event
from src.auth.service import AuthenticatedOperator
from src.observer.manager import context_manager
from src.observer.native_notification_queue import native_notification_queue

logger = logging.getLogger(__name__)

router = APIRouter()
router.include_router(_artifacts_router)


_DAEMON_ID_HEADER = "X-Seraph-Daemon-Id"


def _require_authenticated_daemon(request: Request, worker_id: str) -> tuple[str, str]:
    """Bind a daemon receipt to the authenticated request and worker id.

    The lease owner in the JSON/query payload is not an authentication
    credential. ``OperatorAuthMiddleware`` establishes the operator session;
    this header binding prevents mixing one daemon's claim with another
    daemon's receipt or accidentally omitting the device identity.
    """
    if getattr(request.state, "operator", None) is None:
        raise HTTPException(status_code=401, detail="authenticated daemon request is required")
    presented = request.headers.get(_DAEMON_ID_HEADER, "").strip()
    if not presented:
        raise HTTPException(status_code=401, detail="daemon identity header is required")
    if presented != worker_id:
        raise HTTPException(status_code=401, detail="daemon identity does not match worker_id")
    return _require_authenticated_operator_binding(request)


def _require_authenticated_operator_binding(request: Request) -> tuple[str, str]:
    """Resolve the authenticated browser principal and operator session."""
    operator = getattr(request.state, "operator", None)
    principal = getattr(operator, "principal", None)
    principal_id = getattr(principal, "principal_id", None)
    operator_session_id = str(getattr(operator, "session_id", "") or "")
    principal_type = getattr(getattr(principal, "principal_type", None), "value", getattr(principal, "principal_type", None))
    if (
        not isinstance(operator, AuthenticatedOperator)
        or not principal_id
        or not operator_session_id
        or principal_type != "operator"
        or not bool(getattr(principal, "authenticated", False))
        or bool(getattr(principal, "revoked", False))
        or str(getattr(principal, "operator_session_id", "") or "") != operator_session_id
    ):
        raise HTTPException(status_code=401, detail={"code": "authenticated_operator_required"})
    return str(principal_id), operator_session_id


@router.get("/observer/state")
async def get_observer_state(request: Request):
    """Return the authenticated operator's context snapshot."""
    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    return context_manager.get_context(
        owner_principal_id=owner_principal_id,
        owner_session_id=operator_session_id,
    ).to_dict()


_MAX_CONTEXT_REQUEST_BYTES = 1024 * 1024


async def _require_context_ingress_auth(request: Request) -> dict[str, str] | None:
    """Authenticate a context post before any body byte is read (#1248).

    The daemon posts with no Origin and no cookie; the middleware then marks
    the request as native edge ingress and establishes no operator session,
    so the paired-edge credential is mandatory. Any other request must carry
    the operator session the middleware established.
    """
    if getattr(request.state, "native_edge_ingress", False):
        uploader, _policy = await _authenticate_paired_daemon(request)
        return uploader
    if getattr(request.state, "operator", None) is None:
        raise HTTPException(status_code=401, detail={"code": "authenticated_operator_required"})
    return None


@router.post(
    "/observer/context",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": ScreenContextRequest.model_json_schema()}},
        }
    },
)
async def post_screen_context(request: Request):
    """Receive screen context from the native daemon or the operator path."""
    uploader = await _require_context_ingress_auth(request)
    raw = await _read_bounded_body(
        request, limit=_MAX_CONTEXT_REQUEST_BYTES, too_large_code="context_request_too_large"
    )
    try:
        body = ScreenContextRequest.model_validate_json(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "invalid_context_request"}) from exc
    context_manager.update_screen_context(body.active_window, body.screen_context, user_present=body.user_present)
    if uploader is not None and body.active_window is not None:
        from src.runtime_plugins.coach_seam import coach_seam

        if coach_seam.evaluate() is None:
            context_manager.record_coach_paired_input(
                uploader["owner_principal_id"], uploader["device_id"], uploader["pairing_id"],
                active_window=body.active_window, present=body.user_present,
            )
    await log_integration_event(
        integration_type="observer_daemon",
        name="screen_context",
        outcome="received",
        details={
            "has_active_window": body.active_window is not None,
            "has_screen_context": body.screen_context is not None,
            "has_observation": body.observation is not None,
            "blocked": body.observation.blocked if body.observation is not None else None,
        },
    )

    # Persist structured observation if present
    if body.observation is not None:
        try:
            from src.observer.screen_repository import screen_observation_repo

            obs_data = body.observation
            timestamp = (
                datetime.fromtimestamp(body.switch_timestamp, tz=timezone.utc)
                if body.switch_timestamp
                else None
            )

            details = list(obs_data.details or [])
            if obs_data.capture_artifacts:
                details.append(
                    "capture_artifacts:"
                    + json.dumps(obs_data.capture_artifacts, sort_keys=True, separators=(",", ":"))
                )

            await screen_observation_repo.create(
                app_name=obs_data.app or "",
                window_title=obs_data.window_title or "",
                activity_type=obs_data.activity or "other",
                project=obs_data.project,
                summary=obs_data.summary,
                details=details or None,
                blocked=obs_data.blocked,
                timestamp=timestamp,
            )
            await log_integration_event(
                integration_type="observer_daemon",
                name="screen_context",
                outcome="persisted",
                details={
                    "app": obs_data.app or "",
                    "activity_type": obs_data.activity or "other",
                    "blocked": obs_data.blocked,
                    "has_switch_timestamp": body.switch_timestamp is not None,
                },
            )
        except Exception as exc:
            await log_integration_event(
                integration_type="observer_daemon",
                name="screen_context",
                outcome="persist_failed",
                details={
                    "app": body.observation.app or "",
                    "activity_type": body.observation.activity or "other",
                    "blocked": body.observation.blocked,
                    "error": str(exc),
                },
            )
            logger.exception("Failed to persist screen observation")

    return {"status": "ok"}


_CAPTURE_CAPABILITY = "media.ingest"
_CAPTURE_DATA_PURPOSE = "screen_capture"


async def _authenticate_paired_daemon(request: Request):
    """Authenticate the daemon with its scoped paired-edge credential.

    Shared by the capture upload and the native context post (#1248), so both
    native ingress paths enforce one credential, lifecycle and policy check.

    This reuses the paired-edge credential path (vault-held secret, owner
    principal re-authentication, active pairing lifecycle); it never accepts
    a browser cookie or a fingerprint as authentication.
    """
    from src.api.nodes import _edge_credential, _find_adapter, _node_inventory
    from src.extensions.node_pairing import _scope_digest, _scope_key
    from src.extensions.paired_edge import (
        DEFAULT_NODE_EXTENSION_ID,
        DEFAULT_NODE_REFERENCE,
        _policy_from_entry,
        verify_pairing_credential,
    )
    from src.observer.local_capture_upload import UploadPolicy
    from src.extensions.state import load_extension_state_payload

    presented = _edge_credential(request)
    device_id = request.headers.get("x-seraph-node-device", "").strip()
    pairing_id = request.headers.get("x-seraph-node-pairing", "").strip()
    if not device_id or not pairing_id:
        raise HTTPException(status_code=401, detail={"code": "pairing_identity_required"})
    extension_id = request.headers.get("x-seraph-node-extension", "").strip() or DEFAULT_NODE_EXTENSION_ID
    reference = request.headers.get("x-seraph-node-reference", "").strip() or DEFAULT_NODE_REFERENCE
    state_payload = load_extension_state_payload()
    try:
        adapter = _find_adapter(_node_inventory(state_payload), extension_id=extension_id, reference=reference)
    except HTTPException as exc:
        raise HTTPException(status_code=401, detail={"code": "pairing_not_found"}) from exc
    try:
        entry, state = await verify_pairing_credential(
            state_payload,
            extension_id=adapter.extension_id,
            reference=adapter.reference,
            name=adapter.name,
            presented_credential=presented,
            device_id=None if pairing_id else device_id,
            pairing_id=pairing_id,
        )
    except ValueError as exc:
        code = str(exc)
        status_code = 503 if code in {"credential_unavailable", "credential_not_configured"} else 401
        raise HTTPException(status_code=status_code, detail={"code": code}) from exc
    if state.lifecycle.value != "paired":
        raise HTTPException(status_code=403, detail={"code": f"pairing_{state.lifecycle.value}"})
    if state.device_id != device_id or state.pairing_id != pairing_id:
        raise HTTPException(status_code=403, detail={"code": "pairing_identity_mismatch"})
    if state.expires_at is not None:
        expires_at = state.expires_at if state.expires_at.tzinfo else state.expires_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) >= expires_at:
            raise HTTPException(status_code=403, detail={"code": "pairing_expired"})
    # Enforce the pairing's stored policy exactly like edge ingress does
    # (node_pairing.validate_pairing_request): capability, data purpose and
    # credential scope here; media type and size once the bytes are sniffed.
    policy = _policy_from_entry(entry)
    if policy.allow_action_authority:
        raise HTTPException(status_code=403, detail={"code": "action_authority_forbidden"})
    if _CAPTURE_CAPABILITY not in policy.allowed_capabilities:
        raise HTTPException(status_code=403, detail={"code": "capability_scope_not_allowed"})
    if _CAPTURE_DATA_PURPOSE not in policy.allowed_data_purposes:
        raise HTTPException(status_code=403, detail={"code": "data_purpose_not_allowed"})
    if state.credential_scope_digest is not None and state.credential_scope_digest != _scope_digest(
        _scope_key(
            device_id=device_id,
            pairing_id=pairing_id,
            capability_scope=_CAPTURE_CAPABILITY,
            data_purpose=_CAPTURE_DATA_PURPOSE,
        )
    ):
        raise HTTPException(status_code=403, detail={"code": "credential_scope_mismatch"})
    uploader = {
        "owner_principal_id": str(entry.get("owner_principal_id") or ""),
        "device_id": device_id,
        "pairing_id": pairing_id,
    }
    return uploader, UploadPolicy(
        allowed_media_types=tuple(policy.allowed_media_types),
        max_content_bytes=int(policy.max_content_bytes),
    )


async def authenticate_paired_daemon_operator(request: Request) -> tuple[dict[str, str], AuthenticatedOperator]:
    """Authenticate the paired daemon credential and resolve its live owner operator."""
    from src.auth.service import authenticate_principal

    uploader, _policy = await _authenticate_paired_daemon(request)
    operator = await authenticate_principal(uploader["owner_principal_id"])
    return uploader, operator


@contextlib.asynccontextmanager
async def _coach_paired_handoff(request: Request, owner: str):
    from src.extensions.state import ExtensionStateBusy, held_extension_state_lock

    try:
        with held_extension_state_lock(shared=True):
            uploader, _policy = await _authenticate_paired_daemon(request)
            if uploader["owner_principal_id"] != owner:
                raise HTTPException(status_code=403, detail={"code": "pairing_owner_mismatch"})
            yield uploader
    except (ExtensionStateBusy, OSError) as exc:
        raise HTTPException(status_code=503, detail={"code": "coach_pairing_state_unavailable"}) from exc


async def _read_bounded_body(request: Request, *, limit: int, too_large_code: str = "capture_too_large") -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise HTTPException(status_code=413, detail={"code": too_large_code})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "invalid_content_length"}) from exc
    chunks: list[bytes] = []
    received = 0
    # Closed on every exit (the bound raises mid-stream), not by the collector.
    async with contextlib.aclosing(request.stream()) as body_chunks:
        async for chunk in body_chunks:
            received += len(chunk)
            if received > limit:
                raise HTTPException(status_code=413, detail={"code": too_large_code})
            chunks.append(chunk)
    return b"".join(chunks)


@router.post("/observer/captures")
async def upload_local_capture(request: Request):
    """Accept one allowed daemon capture over the authenticated local path (ADR-035).

    The capture is stored privately (0700 dir / 0600 file, atomic rename) under
    the governed screenshot folder and becomes a ScreenObservation through the
    shared folder ingest/dedupe code, queued for governed vision analysis.
    No inference happens here.
    """
    import base64
    import binascii

    from src.observer.local_capture_upload import (
        MAX_REQUEST_BYTES,
        LocalCaptureRejected,
        ingest_local_capture,
        upload_rate_limiter,
    )
    from src.observer.screen_analysis_settings import effective_screen_analysis_enabled

    # Authenticate before reading or parsing any bytes; native captures never accept Origin or Cookie.
    if "origin" in request.headers or "cookie" in request.headers:
        raise HTTPException(status_code=401, detail={"code": "native_capture_ingress_required"})
    uploader, policy = await _authenticate_paired_daemon(request)
    if not effective_screen_analysis_enabled():
        raise HTTPException(status_code=403, detail={"code": "screen_capture_disabled"})
    if not upload_rate_limiter.allow(f"{uploader['device_id']}:{uploader['pairing_id']}"):
        raise HTTPException(
            status_code=429,
            detail={"code": "capture_rate_limited"},
            headers={"Retry-After": "60"},
        )
    raw = await _read_bounded_body(request, limit=MAX_REQUEST_BYTES)
    try:
        body = LocalCaptureUploadRequest.model_validate_json(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "invalid_capture_request"}) from exc
    try:
        content = base64.b64decode(body.content_base64.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError, binascii.Error) as exc:
        raise HTTPException(status_code=422, detail={"code": "content_base64_invalid"}) from exc
    try:
        result = await ingest_local_capture(
            content=content,
            app_name=body.app_name,
            window_title=body.window_title,
            captured_at=body.captured_at,
            capture_id=body.capture_id,
            local_analysis=body.local_analysis.model_dump(exclude_none=True) if body.local_analysis else None,
            uploader=uploader,
            policy=policy,
        )
    except LocalCaptureRejected as exc:
        await log_integration_event(
            integration_type="observer_daemon",
            name="local_capture_upload",
            outcome="rejected",
            details={"reason": exc.code, "device_id": uploader["device_id"]},
        )
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code}) from exc
    upload_details: dict[str, Any] = {
        "reason": result.reason,
        "capture_id": result.capture_id,
        "observation_id": result.observation_id,
        "device_id": uploader["device_id"],
    }
    if result.pruned_files:
        upload_details["pruned_files"] = result.pruned_files
        upload_details["pruned_bytes"] = result.pruned_bytes
    if result.capture_store_over_cap:
        upload_details["capture_store_over_cap"] = True
    await log_integration_event(
        integration_type="observer_daemon",
        name="local_capture_upload",
        outcome=result.status,
        details=upload_details,
    )
    if result.prune_skipped_reason:
        await log_integration_event(
            integration_type="observer_daemon",
            name="capture_store_prune",
            outcome="failed",
            details={"reason": result.prune_skipped_reason, "device_id": uploader["device_id"]},
        )
    return JSONResponse(
        {
            "schema": "seraph.local_capture_upload.v1",
            "status": result.status,
            "reason_code": result.reason,
            "capture_id": result.capture_id,
            "observation_id": result.observation_id,
            "content_hash": f"sha256:{result.image_sha256}",
            # True when the private store is still above archive_max_mb after
            # this request's bounded prune (or the prune was cut short).
            "capture_store_over_cap": result.capture_store_over_cap,
        },
        status_code=201 if result.status == "accepted" else 200,
    )


@router.get("/observer/daemon-status", response_model=DaemonStatusResponse)
async def daemon_status(request: Request):
    """Return daemon connectivity status based on heartbeat timestamp."""
    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    return await _daemon_status_payload(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )


_AUTOMATION_PERMISSION_NEEDLES = (
    "-1743",
    "-10827",
    "not authorised to send apple events",
    "not authorized to send apple events",
    "system events got an error",
)

_AUTOMATION_PERMISSION_HINT = (
    "Grant Automation permission for the terminal running Seraph to control "
    "System Events in System Settings > Privacy & Security > Automation, then "
    "restart with ./manage.sh -e dev daemon start."
)

_DAEMON_DISABLED_HINT = (
    "Set DAEMON_ENABLED=true in .env.dev and start it with "
    "./manage.sh -e dev daemon start when native desktop presence is wanted."
)


def _classify_daemon_status(
    daemon_status: dict[str, object],
) -> dict[str, str | bool | None]:
    enabled_value = os.environ.get("DAEMON_ENABLED")
    if enabled_value is not None and enabled_value.strip().lower() != "true":
        return {
            "state": "disabled",
            "last_error": "Native daemon is configured off for this environment.",
            "last_error_kind": "configured_off",
            "status_reason": "The desktop link is turned off (DAEMON_ENABLED=false).",
            "recovery_hint": _DAEMON_DISABLED_HINT,
        }

    last_error = daemon_status.get("last_error")
    last_error_text = last_error if isinstance(last_error, str) else ""
    last_error_kind = daemon_status.get("last_error_kind")
    last_error_kind_text = last_error_kind if isinstance(last_error_kind, str) else None
    normalized_error = f"{last_error_kind_text or ''} {last_error_text}".lower()
    if any(needle in normalized_error for needle in _AUTOMATION_PERMISSION_NEEDLES):
        return {
            "state": daemon_status.get("state") if isinstance(daemon_status.get("state"), str) else "error",
            "last_error": last_error_text or "macOS denied Automation access to System Events.",
            "last_error_kind": "automation_permission_denied",
            "status_reason": "macOS Automation permission is blocking native desktop presence.",
            "recovery_hint": _AUTOMATION_PERMISSION_HINT,
        }

    return {
        "state": daemon_status.get("state") if isinstance(daemon_status.get("state"), str) else None,
        "last_error": last_error_text or None,
        "last_error_kind": last_error_kind_text,
        "status_reason": None,
        "recovery_hint": None,
    }


async def _daemon_status_payload(
    *,
    owner_principal_id: str | None = None,
    operator_session_id: str | None = None,
) -> dict[str, str | int | float | bool | None]:
    ctx = context_manager.get_context(
        owner_principal_id=owner_principal_id,
        owner_session_id=operator_session_id,
    )
    daemon_status = _read_daemon_status_file()
    classified = _classify_daemon_status(daemon_status)
    connected = context_manager.is_daemon_connected(
        owner_principal_id=owner_principal_id,
        owner_session_id=operator_session_id,
    )
    pending_notification_count = await native_notification_queue.count(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    recoveries = await native_notification_queue.recovery(
        limit=100,
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    unknown_notification_count = sum(
        1
        for item in recoveries
        if bool(item.get("recovery_required"))
    )
    return {
        "connected": connected,
        "daemon_alive": bool(daemon_status.get("alive")),
        "last_post": ctx.last_daemon_post,
        "active_window": ctx.active_window,
        "has_screen_context": bool(ctx.screen_context),
        "capture_mode": ctx.capture_mode,
        "daemon_state": classified.get("state"),
        "daemon_status_updated_at": daemon_status.get("updated_at"),
        "screen_analysis": daemon_status.get("screen_analysis"),
        "capture_ready": daemon_status.get("capture_ready"),
        "last_error": classified.get("last_error"),
        "last_error_kind": classified.get("last_error_kind"),
        "status_reason": classified.get("status_reason"),
        "recovery_hint": classified.get("recovery_hint"),
        "pending_notification_count": pending_notification_count,
        "recovery_notification_count": len(recoveries),
        "unknown_notification_count": unknown_notification_count,
        "last_native_notification_at": (
            ctx.last_native_notification_at.isoformat()
            if ctx.last_native_notification_at is not None
            else None
        ),
        "last_native_notification_title": ctx.last_native_notification_title,
        "last_native_notification_outcome": ctx.last_native_notification_outcome,
    }


def _daemon_status_file_path() -> Path:
    configured = os.environ.get("SERAPH_DAEMON_STATUS_FILE", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(settings.workspace_dir).expanduser().resolve() / "daemon-status.json"


def _read_daemon_status_file(max_age_seconds: float = 45) -> dict[str, object]:
    path = _daemon_status_file_path()
    status: dict[str, object] = {
        "state": "unknown",
        "screen_analysis": "unknown",
        "capture_ready": False,
        "alive": False,
        "last_error": None,
        "last_error_kind": None,
        "updated_at": None,
    }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return status
    if not isinstance(payload, dict):
        return status
    for key in ("state", "screen_analysis", "last_error", "last_error_kind", "updated_at"):
        value = payload.get(key)
        if value is None or isinstance(value, str):
            status[key] = value
    status["capture_ready"] = bool(payload.get("capture_ready", False))
    updated_at = status["updated_at"]
    if isinstance(updated_at, str) and status["state"] == "running":
        try:
            parsed = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            status["alive"] = (datetime.now(timezone.utc) - parsed).total_seconds() < max_age_seconds
        except ValueError:
            status["alive"] = False
    return status


def _observer_presence_surface_payload() -> dict[str, Any]:
    from src.extensions.lifecycle import list_extensions
    from src.extensions.browser_providers import list_browser_provider_inventory
    from src.extensions.node_adapters import list_node_adapter_inventory
    from src.extensions.registry import ExtensionRegistry, default_manifest_roots_for_workspace
    from src.extensions.state import connector_enabled_overrides, load_extension_state_payload
    from config.settings import settings

    payload = list_extensions()
    extensions = [
        item
        for item in payload.get("extensions", [])
        if isinstance(item, dict)
    ]
    package_label_by_id = {
        str(item.get("id") or "").strip(): (
            str(item.get("display_name") or item.get("id") or "").strip() or "Extension package"
        )
        for item in extensions
        if str(item.get("id") or "").strip()
    }

    surfaces_by_id: dict[str, dict[str, Any]] = {}
    for extension in extensions:
        contributions = extension.get("contributions")
        if not isinstance(contributions, list):
            continue
        package_label = str(extension.get("display_name") or extension.get("id") or "").strip() or "Extension package"
        package_id = str(extension.get("id") or "").strip() or None
        for contribution in contributions:
            if not isinstance(contribution, dict):
                continue
            contribution_type = str(contribution.get("type") or "")
            if contribution_type not in _PRESENCE_CONTRIBUTION_TYPES:
                continue
            status = _presence_surface_status(contribution)
            active = _extension_contribution_active(contribution)
            ready = _presence_surface_ready(contribution)
            attention = _presence_surface_attention(contribution)
            boundary_pairing = _presence_surface_boundary_pairing_fields(
                contribution,
                kind=_presence_surface_kind(contribution_type),
            )
            if boundary_pairing.get("device_reach_allowed") is False:
                ready = False
                attention = True
            follow_up_prompt = _presence_surface_follow_up_prompt(contribution)
            if contribution_type in {"browser_providers", "node_adapters"} and status not in {
                "planned",
                "overridden",
                "invalid",
                "invalid_config",
            }:
                continue
            if not (
                active
                or attention
                or follow_up_prompt
                or status in {"planned", "overridden", "disabled"}
            ):
                continue
            surface_id = (
                f"{contribution_type}:{package_id or package_label}:"
                f"{str(contribution.get('reference') or contribution.get('name') or contribution.get('transport') or contribution.get('source_type') or '')}"
            )
            surfaces_by_id[surface_id] = {
                "id": surface_id,
                "kind": _presence_surface_kind(contribution_type),
                "label": _presence_surface_label(contribution),
                "package_label": package_label,
                "package_id": package_id,
                "status": status,
                "active": active,
                "ready": ready,
                "attention": attention,
                "detail": _presence_surface_detail(contribution, package_label=package_label),
                "repair_hint": _presence_surface_repair_hint(contribution),
                "follow_up_hint": (
                    "Use operator review before routing external follow-through through this surface."
                    if follow_up_prompt
                    else None
                ),
                "follow_up_prompt": follow_up_prompt,
                "transport": (
                    str(contribution.get("transport") or "").strip() or None
                    if contribution_type == "channel_adapters"
                    else None
                ),
                "source_type": (
                    str(contribution.get("source_type") or "").strip() or None
                    if contribution_type == "observer_definitions"
                    else None
                ),
                "provider_kind": (
                    str(contribution.get("provider_kind") or "").strip() or None
                    if contribution_type == "browser_providers"
                    else None
                ),
                "execution_mode": None,
                "adapter_kind": (
                    str(contribution.get("adapter_kind") or "").strip() or None
                    if contribution_type == "node_adapters"
                    else None
                ),
                "selected": False,
                "requires_network": bool(contribution.get("requires_network", False)),
                "requires_daemon": bool(contribution.get("requires_daemon", False)),
                **boundary_pairing,
            }

    state_payload = load_extension_state_payload()
    state_by_id = state_payload.get("extensions") if isinstance(state_payload, dict) else None
    snapshot = ExtensionRegistry(
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    ).snapshot()
    enabled_overrides = connector_enabled_overrides(state_by_id if isinstance(state_by_id, dict) else None)

    browser_inventory = list_browser_provider_inventory(
        snapshot.list_contributions("browser_providers"),
        state_by_id=state_by_id if isinstance(state_by_id, dict) else None,
        enabled_overrides=enabled_overrides,
    )
    packaged_browser_inventory = [item for item in browser_inventory if item.extension_id != "seraph.runtime-browser"]
    for item in packaged_browser_inventory:
        runtime_state = str(getattr(item, "runtime_state", "") or "unknown")
        ready = runtime_state == "ready"
        attention = runtime_state in {"requires_config", "disabled", "staged_local_fallback"}
        boundary_pairing = _presence_surface_boundary_pairing_fields(item, kind="browser_provider")
        if boundary_pairing.get("device_reach_allowed") is False:
            ready = False
            attention = True
        follow_up_prompt = _browser_provider_follow_up_prompt(item)
        package_id = str(getattr(item, "extension_id", "") or "").strip()
        package_label = package_label_by_id.get(package_id, package_id or "Extension package")
        if not (bool(getattr(item, "enabled", False)) or attention or follow_up_prompt):
            continue
        surface_id = f"browser_providers:{package_id}:{item.reference}"
        surfaces_by_id[surface_id] = {
            "id": surface_id,
            "kind": "browser_provider",
            "label": str(getattr(item, "name", "") or "browser provider"),
            "package_label": package_label,
            "package_id": package_id or None,
            "status": runtime_state,
            "active": bool(getattr(item, "enabled", False)),
            "ready": ready,
            "attention": attention,
            "detail": _browser_provider_surface_detail(item, package_label=package_label),
            "repair_hint": _browser_provider_surface_repair_hint(item),
            "follow_up_hint": (
                "Use operator review before routing browser-assisted follow-through through this provider."
                if follow_up_prompt
                else None
            ),
            "follow_up_prompt": follow_up_prompt,
            "transport": None,
            "source_type": None,
            "provider_kind": str(getattr(item, "provider_kind", "") or "") or None,
            "execution_mode": str(getattr(item, "execution_mode", "") or "") or None,
            "adapter_kind": None,
            "selected": bool(getattr(item, "selected", False)),
            "requires_network": bool(getattr(item, "requires_network", False)),
            "requires_daemon": bool(getattr(item, "requires_daemon", False)),
            **boundary_pairing,
        }

    node_inventory = list_node_adapter_inventory(
        snapshot.list_contributions("node_adapters"),
        state_by_id=state_by_id if isinstance(state_by_id, dict) else None,
        enabled_overrides=enabled_overrides,
    )
    for item in node_inventory:
        runtime_state = str(getattr(item, "runtime_state", "") or "unknown")
        ready = runtime_state in {"staged_link", "staged_canvas"}
        attention = runtime_state in {"requires_config", "disabled"}
        boundary_pairing = _presence_surface_boundary_pairing_fields(item, kind="node_adapter")
        if boundary_pairing.get("device_reach_allowed") is False:
            ready = False
            attention = True
        follow_up_prompt = (
            _node_adapter_follow_up_prompt(item)
            if _presence_surface_allows_follow_up(boundary_pairing)
            else None
        )
        package_id = str(getattr(item, "extension_id", "") or "").strip()
        package_label = package_label_by_id.get(package_id, package_id or "Extension package")
        if not (bool(getattr(item, "enabled", False)) or attention or follow_up_prompt):
            continue
        surface_id = f"node_adapters:{package_id}:{item.reference}"
        pairing = _record_mapping(item, "pairing", "device_pairing")
        surfaces_by_id[surface_id] = {
            "id": surface_id,
            "kind": "node_adapter",
            "label": str(getattr(item, "name", "") or "node adapter"),
            "package_label": package_label,
            "package_id": package_id or None,
            "status": runtime_state,
            "active": bool(getattr(item, "enabled", False)),
            "ready": ready,
            "attention": attention,
            "detail": _node_adapter_surface_detail(item, package_label=package_label),
            "repair_hint": _node_adapter_surface_repair_hint(item),
            "follow_up_hint": (
                "Use operator review before routing companion or device follow-through through this surface."
                if follow_up_prompt
                else None
            ),
            "follow_up_prompt": follow_up_prompt,
            "transport": None,
            "source_type": None,
            "provider_kind": None,
            "execution_mode": None,
            "adapter_kind": str(getattr(item, "adapter_kind", "") or "") or None,
            "selected": False,
            "requires_network": bool(getattr(item, "requires_network", False)),
            "requires_daemon": bool(getattr(item, "requires_daemon", False)),
            **boundary_pairing,
            "last_seen_at": pairing.get("last_seen_at"),
            "last_ingest_at": pairing.get("last_ingest_at"),
            "last_capture_at": pairing.get("last_capture_at"),
            "last_transport_status": pairing.get("last_transport_status"),
            "spool_count": pairing.get("spool_count", 0),
            "spool_bytes": pairing.get("spool_bytes", 0),
            "spool_oldest_at": pairing.get("spool_oldest_at"),
            "recovery_state": pairing.get("recovery_state"),
            "degraded_state": pairing.get("degraded_state"),
            "revision": pairing.get("revision", 0),
        }

    surfaces = sorted(
        surfaces_by_id.values(),
        key=lambda item: (
            0 if bool(item.get("attention")) else 1 if not bool(item.get("ready")) else 2,
            str(item.get("kind") or ""),
            str(item.get("label") or ""),
            str(item.get("package_label") or ""),
        ),
    )
    return {
        "summary": {
            "surface_count": len(surfaces),
            "active_surface_count": sum(1 for item in surfaces if bool(item.get("active"))),
            "ready_surface_count": sum(1 for item in surfaces if bool(item.get("ready"))),
            "attention_surface_count": sum(1 for item in surfaces if bool(item.get("attention"))),
            "paired_surface_count": sum(1 for item in surfaces if item.get("paired") is True),
            "unpaired_surface_count": sum(1 for item in surfaces if item.get("paired") is False),
            "revoked_surface_count": sum(1 for item in surfaces if bool(item.get("revoked"))),
            "blocked_device_surface_count": sum(1 for item in surfaces if item.get("device_reach_allowed") is False),
        },
        "surfaces": surfaces,
    }


def _observer_reach_payload() -> dict[str, list[dict[str, Any]]]:
    from src.extensions.channel_routing import (
        SUPPORTED_CHANNEL_ROUTE_TRANSPORTS,
        route_runtime_statuses,
        transport_runtime_status,
    )
    from src.extensions.state import load_extension_state_payload
    from src.observer.delivery import _active_channel_adapters
    from src.scheduler.connection_manager import ws_manager

    active_transports = _active_channel_adapters()
    websocket_connection_count = ws_manager.active_count
    daemon_connected = context_manager.is_daemon_connected()
    daemon_status = _classify_daemon_status(_read_daemon_status_file())
    daemon_unavailable_status = {
        "last_error_kind": (
            daemon_status.get("last_error_kind") if isinstance(daemon_status.get("last_error_kind"), str) else None
        ),
        "recovery_hint": (
            daemon_status.get("recovery_hint") if isinstance(daemon_status.get("recovery_hint"), str) else None
        ),
    }
    from src.extensions.telegram_transport import default_telegram_transport

    telegram_available = default_telegram_transport.is_ready_for_unattended_delivery()
    state_payload = load_extension_state_payload()
    return {
        "transport_statuses": [
            transport_runtime_status(
                transport,
                active_transports=active_transports,
                websocket_connection_count=websocket_connection_count,
                daemon_connected=daemon_connected,
                daemon_unavailable_status=daemon_unavailable_status,
                telegram_available=telegram_available,
            )
            for transport in SUPPORTED_CHANNEL_ROUTE_TRANSPORTS
        ],
        "route_statuses": route_runtime_statuses(
            state_payload,
            active_transports=active_transports,
            websocket_connection_count=websocket_connection_count,
            daemon_connected=daemon_connected,
            daemon_unavailable_status=daemon_unavailable_status,
            telegram_available=telegram_available,
        ),
    }


async def build_observer_continuity_snapshot(
    *,
    owner_principal_id: str | None = None,
    operator_session_id: str | None = None,
) -> dict[str, Any]:
    """Build a single live continuity snapshot for browser and daemon surfaces."""
    return await _build_observer_continuity_snapshot_impl(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
        list_notifications=native_notification_queue.list,
        list_sessions=session_manager.list_sessions,
        reach_payload_fn=_observer_reach_payload,
        imported_reach_payload_fn=_observer_imported_reach_payload,
        source_adapter_payload_fn=_observer_source_adapter_payload,
        presence_surface_payload_fn=_observer_presence_surface_payload,
        daemon_status_payload_fn=_daemon_status_payload,
    )


@router.get("/observer/continuity", response_model=ObserverContinuityResponse)
async def get_observer_continuity(request: Request):
    """Return a single continuity snapshot for browser and daemon surfaces."""
    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    return await build_observer_continuity_snapshot(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )


@router.get("/observer/notifications", response_model=NativeNotificationListResponse)
async def list_native_notifications(request: Request):
    """Return pending native notifications for browser-side continuity controls."""
    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    notifications = [
        item.to_dict()
        for item in await native_notification_queue.list(
            owner_principal_id=owner_principal_id,
            operator_session_id=operator_session_id,
        )
    ]
    recoveries = await native_notification_queue.recovery(
        limit=100,
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    return {
        "notifications": notifications,
        "pending_count": len(notifications),
        "recovery_count": len(recoveries),
    }


@router.get(
    "/observer/notifications/recovery",
    response_model=NativeNotificationRecoveryResponse,
)
async def list_native_notification_recovery(
    request: Request,
    limit: int = Query(default=100, ge=1, le=100),
):
    """Expose failed/ambiguous delivery attempts and required recovery state."""
    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    recoveries = await native_notification_queue.recovery(
        limit=limit,
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    return {"recoveries": recoveries, "recovery_count": len(recoveries)}


# An idle daemon polls every few seconds; one empty-poll audit row per worker
# per window keeps the liveness signal without a write per poll (#1074).
_EMPTY_POLL_AUDIT_WINDOW_SECONDS = 300.0
_empty_poll_audited_at: dict[str, float] = {}


def _empty_poll_audit_due(worker_id: str) -> bool:
    now = time.monotonic()
    last = _empty_poll_audited_at.get(worker_id)
    if last is not None and now - last < _EMPTY_POLL_AUDIT_WINDOW_SECONDS:
        return False
    if len(_empty_poll_audited_at) >= 256:
        _empty_poll_audited_at.clear()
    _empty_poll_audited_at[worker_id] = now
    return True


@router.get("/observer/notifications/next", response_model=NativeNotificationPollResponse)
async def get_next_native_notification(
    request: Request,
    worker_id: str | None = Query(default=None, min_length=1, max_length=256),
):
    """Return one claim for the uniquely identified authenticated daemon."""
    if worker_id is None:
        raise HTTPException(status_code=401, detail="worker_id is required for daemon polling")
    owner_principal_id, operator_session_id = _require_authenticated_daemon(request, worker_id)
    from src.runtime_plugins.coach_seam import coach_seam

    claim_scope = {"worker_id": worker_id, "owner_principal_id": owner_principal_id,
                   "operator_session_id": operator_session_id}
    notification = None
    paired_checked = False
    if (
        request.headers.get("x-seraph-node-pairing")
        and "origin" not in request.headers and "cookie" not in request.headers
        and coach_seam.evaluate() is None
    ):
        from src.auth.service import AuthFailure
        from src.coach.journal import CoachImportConflict, CoachJournalAccessDenied
        from src.runtime_plugins.capability_seams import CapabilityUnavailable

        try:
            async with _coach_paired_handoff(request, owner_principal_id) as uploader:
                await coach_seam.journal().offer_native_checkin(
                    request.state.operator, device_id=uploader["device_id"], pairing_id=uploader["pairing_id"],
                )
                notification = await native_notification_queue.claim_next(
                    **claim_scope, coach_device_id=uploader["device_id"], coach_pairing_id=uploader["pairing_id"],
                )
                paired_checked = True
        except (AuthFailure, HTTPException, CapabilityUnavailable, CoachImportConflict, CoachJournalAccessDenied):
            # Coach does not stop existing native notifications.
            pass
    if not paired_checked:
        notification = await native_notification_queue.claim_next(**claim_scope)
    if notification is None:
        if _empty_poll_audit_due(worker_id):
            await log_integration_event(
                integration_type="observer_daemon",
                name="notifications",
                outcome="empty_result",
                details={"pending_count": 0},
                lock_wait_ms=READ_PATH_AUDIT_WAIT_MS,
            )
        return {"notification": None}

    pending_count = await native_notification_queue.count(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    await log_integration_event(
        integration_type="observer_daemon",
        name="notifications",
        outcome="claimed",
        details={
            "notification_id": notification.id,
            "pending_count": pending_count,
            "worker_id": worker_id,
            "delivery_status": notification.delivery_status,
            "intervention_type": notification.intervention_type,
            "urgency": notification.urgency,
        },
    )
    return {"notification": notification.to_dict()}


_MAX_NOTIFICATION_RECEIPT_BYTES = 4096


def _receipt_body_schema(model: type[BaseModel]) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model.model_json_schema()}},
        }
    }


async def _authenticated_notification_receipt(request: Request, model: type[_ReceiptT]) -> tuple[_ReceiptT, str, str]:
    """Authenticate a daemon notification receipt before reading its body (#1258).

    The daemon posts ack/fail/display-attempted with no Origin and no cookie;
    the middleware then marks the request as native edge ingress and resolves
    the local operator session the claim was made under. That path requires
    the paired-edge credential, owned by that operator, before any body byte
    is read. Any other request must carry the operator session the middleware
    established. The daemon identity header still binds the receipt to the
    claiming worker.
    """
    if getattr(request.state, "native_edge_ingress", False):
        uploader, _policy = await _authenticate_paired_daemon(request)
        owner_principal_id, _session_id = _require_authenticated_operator_binding(request)
        if uploader["owner_principal_id"] != owner_principal_id:
            raise HTTPException(status_code=403, detail={"code": "pairing_owner_mismatch"})
        request.state.coach_receipt_device_id = uploader["device_id"]
        request.state.coach_receipt_pairing_id = uploader["pairing_id"]
    elif getattr(request.state, "operator", None) is None:
        raise HTTPException(status_code=401, detail="authenticated daemon request is required")
    raw = await _read_bounded_body(
        request,
        limit=_MAX_NOTIFICATION_RECEIPT_BYTES,
        too_large_code="notification_receipt_too_large",
    )
    try:
        body = model.model_validate_json(raw)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "invalid_notification_receipt"}) from exc
    owner_principal_id, operator_session_id = _require_authenticated_daemon(request, body.worker_id)
    return body, owner_principal_id, operator_session_id


@router.post(
    "/observer/notifications/{notification_id}/ack",
    response_model=NotificationAckResponse,
    openapi_extra=_receipt_body_schema(NotificationAckRequest),
)
async def ack_native_notification(
    notification_id: str,
    request: Request,
):
    """Acknowledge a native notification after the daemon displays it."""
    from src.guardian.feedback import guardian_feedback_repository

    body, owner_principal_id, operator_session_id = await _authenticated_notification_receipt(
        request, NotificationAckRequest
    )
    notification = await native_notification_queue.get(
        notification_id,
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    acked = await native_notification_queue.ack(
        notification_id,
        worker_id=body.worker_id,
        fencing_token=body.fencing_token,
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
        coach_device_id=getattr(request.state, "coach_receipt_device_id", None),
        coach_pairing_id=getattr(request.state, "coach_receipt_pairing_id", None),
    )
    intervention_id = notification.intervention_id if notification is not None else None
    if acked and intervention_id:
        try:
            await guardian_feedback_repository.record_feedback(
                intervention_id,
                feedback_type="acknowledged",
                latest_outcome="notification_acked",
            )
        except Exception:
            logger.debug("Failed to persist native notification acknowledgement", exc_info=True)
    if acked:
        context_manager.record_native_notification(
            title=notification.title if notification is not None else None,
            outcome="acked",
        )
    await log_integration_event(
        integration_type="observer_daemon",
        name="notifications",
        outcome="acked" if acked else "ack_missing",
        details={
            "notification_id": notification_id,
            "intervention_id": intervention_id,
            "worker_id": body.worker_id,
        },
    )
    return {"acked": acked}


@router.post(
    "/observer/notifications/{notification_id}/fail",
    response_model=NotificationFailureResponse,
    openapi_extra=_receipt_body_schema(NotificationFailureRequest),
)
async def fail_native_notification(
    notification_id: str,
    request: Request,
):
    """Record an ambiguous native-display failure for operator recovery."""
    body, owner_principal_id, operator_session_id = await _authenticated_notification_receipt(
        request, NotificationFailureRequest
    )
    failed = await native_notification_queue.fail(
        notification_id,
        reason=body.reason,
        worker_id=body.worker_id,
        fencing_token=body.fencing_token,
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
        coach_device_id=getattr(request.state, "coach_receipt_device_id", None),
        coach_pairing_id=getattr(request.state, "coach_receipt_pairing_id", None),
    )
    await log_integration_event(
        integration_type="observer_daemon",
        name="notifications",
        outcome="failed" if failed else "failure_missing",
        details={"notification_id": notification_id, "worker_id": body.worker_id},
    )
    return {"failed": failed}


@router.post(
    "/observer/notifications/{notification_id}/display-attempted",
    response_model=NotificationDisplayAttemptResponse,
    openapi_extra=_receipt_body_schema(NotificationDisplayAttemptRequest),
)
async def mark_native_notification_display_attempted(
    notification_id: str,
    request: Request,
):
    """Record the fenced handoff immediately before an OS display attempt."""
    body, owner_principal_id, operator_session_id = await _authenticated_notification_receipt(
        request, NotificationDisplayAttemptRequest
    )
    scope = {
        "worker_id": body.worker_id, "fencing_token": body.fencing_token,
        "owner_principal_id": owner_principal_id, "operator_session_id": operator_session_id,
    }
    # The ordinary mark path never marks a Coach notice. Identify a Coach
    # row through the same owner scope before taking its extra pairing lock.
    current = None
    if getattr(request.state, "coach_receipt_device_id", None) is not None:
        current = await native_notification_queue.get(
            notification_id, owner_principal_id=owner_principal_id, operator_session_id=operator_session_id,
        )
    if current is not None and current.intervention_type == "coach_checkin":
        async with _coach_paired_handoff(request, owner_principal_id) as uploader:
            marked = await native_notification_queue.mark_display_attempted(
                notification_id, **scope, coach_device_id=uploader["device_id"],
                coach_pairing_id=uploader["pairing_id"],
            )
    else:
        marked = await native_notification_queue.mark_display_attempted(notification_id, **scope)
    await log_integration_event(
        integration_type="observer_daemon",
        name="notifications",
        outcome="display_attempted" if marked else "display_attempt_missing",
        details={
            "notification_id": notification_id,
            "worker_id": body.worker_id,
            "fencing_token": body.fencing_token,
        },
    )
    return {"display_attempted": marked}


@router.post(
    "/observer/notifications/{notification_id}/reconcile",
    response_model=NotificationRecoveryResult,
)
async def reconcile_native_notification(
    notification_id: str,
    body: NotificationRecoveryRequest,
    request: Request,
):
    """Requeue one unknown notification only after explicit operator review."""
    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    reconciled = await native_notification_queue.reconcile_unknown(
        notification_id,
        retry=body.action == "retry",
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    await log_integration_event(
        integration_type="observer_daemon",
        name="notifications",
        outcome="reconciled" if reconciled else "reconcile_missing",
        details={
            "notification_id": notification_id,
            "action": body.action,
        },
    )
    return {"reconciled": reconciled}


@router.post("/observer/notifications/{notification_id}/dismiss", response_model=NotificationDismissResponse)
async def dismiss_native_notification(notification_id: str, request: Request):
    """Dismiss a pending native notification from the browser control surface."""
    from src.guardian.feedback import guardian_feedback_repository

    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    notification = await native_notification_queue.dismiss(
        notification_id,
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    if notification is not None and notification.intervention_id:
        try:
            await guardian_feedback_repository.update_outcome(
                notification.intervention_id,
                latest_outcome=(
                    "notification_reconciliation_required"
                    if notification.delivery_status == "unknown"
                    else "notification_dismissed"
                ),
                transport="native_notification",
                notification_id=notification.id,
            )
        except Exception:
            logger.debug("Failed to persist native notification dismissal", exc_info=True)
    if notification is not None:
        context_manager.record_native_notification(
            title=notification.title,
            outcome="unknown" if notification.delivery_status == "unknown" else "dismissed",
        )
    await log_integration_event(
        integration_type="observer_daemon",
        name="notifications",
        outcome=(
            "dismissed_ambiguous"
            if notification is not None and notification.delivery_status == "unknown"
            else "dismissed" if notification is not None else "dismiss_missing"
        ),
        details={
            "notification_id": notification_id,
            "intervention_id": notification.intervention_id if notification is not None else None,
            "source": "browser_controls",
        },
    )
    return {"dismissed": notification is not None}


@router.post("/observer/notifications/dismiss-all", response_model=NotificationDismissAllResponse)
async def dismiss_all_native_notifications(request: Request):
    """Dismiss all pending native notifications from the browser control surface."""
    from src.guardian.feedback import guardian_feedback_repository

    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    notifications = await native_notification_queue.dismiss_all(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    for notification in notifications:
        if notification.intervention_id:
            try:
                await guardian_feedback_repository.update_outcome(
                    notification.intervention_id,
                    latest_outcome=(
                        "notification_reconciliation_required"
                        if notification.delivery_status == "unknown"
                        else "notification_dismissed"
                    ),
                    transport="native_notification",
                    notification_id=notification.id,
                )
            except Exception:
                logger.debug("Failed to persist native notification dismissal", exc_info=True)
    if notifications:
        context_manager.record_native_notification(
            title=notifications[-1].title,
            outcome=(
                "unknown"
                if notifications[-1].delivery_status == "unknown"
                else "dismissed"
            ),
        )
    await log_integration_event(
        integration_type="observer_daemon",
        name="notifications",
        outcome="dismissed_all" if notifications else "dismiss_all_empty",
        details={
            "dismissed_count": len(notifications),
            "source": "browser_controls",
        },
    )
    return {"dismissed_count": len(notifications)}


@router.post("/observer/notifications/test", response_model=NativeNotificationResponse)
async def enqueue_test_native_notification(request: Request):
    """Queue a sample native notification so the operator can verify the desktop path."""
    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    notification = await native_notification_queue.enqueue(
        intervention_id=None,
        title="Seraph desktop shell",
        body="Native presence is connected. This is a test notification.",
        intervention_type="test",
        urgency=1,
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    context_manager.record_native_notification(
        title=notification.title,
        outcome="queued_test",
    )
    pending_count = await native_notification_queue.count(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )
    await log_integration_event(
        integration_type="observer_daemon",
        name="notifications",
        outcome="queued",
        details={
            "notification_id": notification.id,
            "pending_count": pending_count,
            "intervention_type": notification.intervention_type,
            "urgency": notification.urgency,
            "source": "test_endpoint",
        },
    )
    return notification.to_dict()


@router.post(
    "/observer/interventions/{intervention_id}/feedback",
    response_model=InterventionFeedbackResponse,
)
async def post_intervention_feedback(intervention_id: str, body: InterventionFeedbackRequest, request: Request):
    """Record explicit user feedback for a proactive intervention."""
    from src.guardian.feedback import guardian_feedback_repository

    from src.guardian.opportunity_contracts import OpportunityError
    operator = getattr(request.state, "operator", None)
    try:
        updated = await guardian_feedback_repository.record_feedback(
            intervention_id, feedback_type=body.feedback_type, feedback_note=body.note,
            owner_principal_id=getattr(getattr(operator, "principal", None), "principal_id", None),
            original_root_id=getattr(operator, "session_id", None),
        )
    except OpportunityError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code}) from exc
    await log_integration_event(
        integration_type="observer_feedback",
        name="intervention",
        outcome="succeeded" if updated is not None else "empty_result",
        details={
            "intervention_id": intervention_id,
            "feedback_type": body.feedback_type,
            "has_note": bool((body.note or "").strip()),
        },
    )
    return {"recorded": updated is not None}


@router.get("/observer/activity/today")
async def get_activity_today():
    """Return today's activity summary from screen observations."""
    try:
        from src.observer.screen_repository import screen_observation_repo

        summary = await screen_observation_repo.get_daily_summary(date.today())
        return summary
    except Exception:
        logger.exception("Failed to get daily activity summary")
        return {"error": "Failed to retrieve activity summary"}


@router.post("/observer/refresh")
async def post_refresh(request: Request):
    """Debug endpoint — refresh the authenticated operator's context."""
    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    ctx = await context_manager.refresh(
        owner_principal_id=owner_principal_id,
        owner_session_id=operator_session_id,
    )
    return ctx.to_dict()

"""Observer API — context state and daemon integration endpoints."""

import contextlib
import json
import logging
import mimetypes
import os
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import col, select

from config.settings import settings
from src.audit.runtime import READ_PATH_AUDIT_WAIT_MS, log_integration_event
from src.agent.session import session_manager
from src.auth.middleware import _hostname
from src.auth.ownership import require_current_operator_identity
from src.auth.service import AuthFailure, AuthenticatedOperator, LOCAL_ROOT_TOKEN_MARKER, auth_enabled
from src.auth.tailscale_transport import is_tailscale_https_transport
from src.db.engine import get_session
from src.db.models import PairedEdgeArtifact, ScreenObservation
from src.observer.image_metadata import local_image_metadata
from src.observer.manager import context_manager
from src.observer.native_notification_queue import native_notification_queue

logger = logging.getLogger(__name__)

router = APIRouter()


def _timeline_timestamp(value: str | datetime | None) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


class ScreenObservationData(BaseModel):
    app: str | None = None
    window_title: str | None = None
    activity: str | None = None
    project: str | None = None
    summary: str | None = None
    details: list[str] | None = None
    capture_artifacts: dict[str, Any] | None = None
    blocked: bool = False


class ScreenContextRequest(BaseModel):
    active_window: str | None = None
    screen_context: str | None = None
    observation: ScreenObservationData | None = None
    switch_timestamp: float | None = None
    user_present: bool = True  # False: the daemon could not check for input


class ScreenshotFolderScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    screenshot_folder: str | None = None
    limit: int = 100


class ScreenshotReanalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reanalysis_reason: str


class NativeNotificationResponse(BaseModel):
    id: str
    intervention_id: str | None = None
    title: str
    body: str
    intervention_type: str | None = None
    urgency: int | None = None
    surface: str = "notification"
    session_id: str | None = None
    conversation_id: str | None = None
    thread_id: str | None = None
    owner_principal_id: str | None = None
    operator_session_id: str | None = None
    device_id: str | None = None
    channel: str = "native_notification"
    transport: str = "native_notification"
    correlation_id: str | None = None
    causation_id: str | None = None
    attachment_refs: list[dict[str, Any]] = Field(default_factory=list)
    thread_label: str | None = None
    thread_source: str = "ambient"
    continuation_mode: str = "open_thread"
    resume_message: str | None = None
    created_at: str
    delivery_status: str = "queued"
    attempt_count: int = 0
    fencing_token: int = 0
    degraded_state: str | None = None
    goal_id: str | None = None
    goal_revision: int | None = None


class NativeNotificationPollResponse(BaseModel):
    notification: NativeNotificationResponse | None = None


class NotificationAckResponse(BaseModel):
    acked: bool


class NotificationAckRequest(BaseModel):
    """Authenticated daemon receipt for the current notification claim."""

    model_config = ConfigDict(extra="forbid")

    worker_id: str = Field(min_length=1, max_length=256)
    fencing_token: int = Field(ge=1)


class NotificationFailureRequest(BaseModel):
    """Bounded daemon failure receipt for a claimed notification."""

    model_config = ConfigDict(extra="forbid")

    reason: str = "display_failed"
    worker_id: str = Field(min_length=1, max_length=256)
    fencing_token: int = Field(ge=1)


class NotificationFailureResponse(BaseModel):
    failed: bool


class NotificationDisplayAttemptRequest(BaseModel):
    """Daemon fence used immediately before handing off to the OS."""

    model_config = ConfigDict(extra="forbid")

    worker_id: str = Field(min_length=1, max_length=256)
    fencing_token: int = Field(ge=1)


class NotificationDisplayAttemptResponse(BaseModel):
    display_attempted: bool


class NativeNotificationListResponse(BaseModel):
    notifications: list[NativeNotificationResponse]
    pending_count: int
    recovery_count: int = 0


class NativeNotificationRecoveryResponse(BaseModel):
    recoveries: list[dict[str, Any]]
    recovery_count: int


_ReceiptT = TypeVar(
    "_ReceiptT", NotificationAckRequest, NotificationFailureRequest, NotificationDisplayAttemptRequest
)


class NotificationRecoveryRequest(BaseModel):
    """Explicit operator decision after reviewing an unknown receipt."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["retry"]


class NotificationRecoveryResult(BaseModel):
    reconciled: bool


class NotificationDismissResponse(BaseModel):
    dismissed: bool


class NotificationDismissAllResponse(BaseModel):
    dismissed_count: int


class DaemonStatusResponse(BaseModel):
    connected: bool
    daemon_alive: bool = False
    last_post: float | None
    active_window: str | None
    has_screen_context: bool
    capture_mode: str
    daemon_state: str | None = None
    daemon_status_updated_at: str | None = None
    screen_analysis: str | None = None
    capture_ready: bool = False
    last_error: str | None = None
    last_error_kind: str | None = None
    status_reason: str | None = None
    recovery_hint: str | None = None
    pending_notification_count: int
    recovery_notification_count: int = 0
    unknown_notification_count: int = 0
    last_native_notification_at: str | None = None
    last_native_notification_title: str | None = None
    last_native_notification_outcome: str | None = None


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


class QueuedInsightResponse(BaseModel):
    id: str
    intervention_id: str | None = None
    session_id: str | None = None
    content_excerpt: str
    intervention_type: str
    urgency: int
    reasoning: str
    thread_id: str | None = None
    thread_label: str | None = None
    thread_source: str = "ambient"
    continuation_mode: str = "open_thread"
    resume_message: str | None = None
    created_at: str


class RecentInterventionResponse(BaseModel):
    id: str
    session_id: str | None = None
    intervention_type: str
    content_excerpt: str
    policy_action: str
    policy_reason: str
    delivery_decision: str | None = None
    latest_outcome: str
    transport: str | None = None
    notification_id: str | None = None
    feedback_type: str | None = None
    thread_id: str | None = None
    thread_label: str | None = None
    thread_source: str = "ambient"
    continuation_mode: str = "open_thread"
    resume_message: str | None = None
    updated_at: str
    continuity_surface: str


class ObserverReachResponse(BaseModel):
    transport_statuses: list[dict[str, Any]]
    route_statuses: list[dict[str, Any]]


class ObserverImportedReachFamilyResponse(BaseModel):
    type: str
    label: str
    total: int
    installed: int
    ready: int
    attention: int
    approval: int
    packages: list[str]


class ObserverImportedReachSummaryResponse(BaseModel):
    family_count: int
    active_family_count: int
    attention_family_count: int
    approval_family_count: int


class ObserverImportedReachResponse(BaseModel):
    summary: ObserverImportedReachSummaryResponse
    families: list[ObserverImportedReachFamilyResponse]


class ObserverSourceAdapterResponse(BaseModel):
    name: str
    provider: str
    source_kind: str
    authenticated: bool
    runtime_state: str
    adapter_state: str
    contracts: list[str]
    degraded_reason: str | None = None
    next_best_sources: list[dict[str, str]]


class ObserverSourceAdapterSummaryResponse(BaseModel):
    adapter_count: int
    ready_adapter_count: int
    degraded_adapter_count: int
    authenticated_adapter_count: int
    authenticated_ready_adapter_count: int
    authenticated_degraded_adapter_count: int


class ObserverSourceAdapterInventoryResponse(BaseModel):
    summary: ObserverSourceAdapterSummaryResponse
    adapters: list[ObserverSourceAdapterResponse]


class ObserverPresenceSurfaceResponse(BaseModel):
    id: str
    kind: str
    label: str
    package_label: str
    package_id: str | None = None
    status: str
    active: bool
    ready: bool
    attention: bool
    detail: str
    repair_hint: str | None = None
    follow_up_hint: str | None = None
    follow_up_prompt: str | None = None
    transport: str | None = None
    source_type: str | None = None
    provider_kind: str | None = None
    execution_mode: str | None = None
    adapter_kind: str | None = None
    selected: bool = False
    requires_network: bool = False
    requires_daemon: bool = False
    boundary_posture: str | None = None
    boundary_scope: str | None = None
    trust_state: str | None = None
    pairing_state: str | None = None
    revocation_state: str | None = None
    paired: bool | None = None
    revoked: bool = False
    requires_pairing: bool = False
    device_reach_allowed: bool | None = None
    blocked_reason: str | None = None
    last_seen_at: str | None = None
    last_ingest_at: str | None = None
    last_capture_at: str | None = None
    last_transport_status: str | None = None
    spool_count: int = 0
    spool_bytes: int = 0
    spool_oldest_at: str | None = None
    recovery_state: str | None = None
    degraded_state: str | None = None
    revision: int = 0


class ObserverPresenceSummaryResponse(BaseModel):
    surface_count: int
    active_surface_count: int
    ready_surface_count: int
    attention_surface_count: int
    paired_surface_count: int = 0
    unpaired_surface_count: int = 0
    revoked_surface_count: int = 0
    blocked_device_surface_count: int = 0


class ObserverPresenceInventoryResponse(BaseModel):
    summary: ObserverPresenceSummaryResponse
    surfaces: list[ObserverPresenceSurfaceResponse]


class ObserverContinuitySummaryResponse(BaseModel):
    continuity_health: str
    primary_surface: str
    recommended_focus: str | None = None
    actionable_thread_count: int
    ambient_item_count: int
    pending_notification_count: int
    queued_insight_count: int
    recent_intervention_count: int
    degraded_route_count: int
    degraded_source_adapter_count: int
    attention_family_count: int
    presence_surface_count: int = 0
    attention_presence_surface_count: int = 0
    paired_presence_surface_count: int = 0
    unpaired_presence_surface_count: int = 0
    revoked_presence_surface_count: int = 0
    blocked_device_surface_count: int = 0


class ObserverContinuityThreadResponse(BaseModel):
    id: str
    thread_id: str | None = None
    thread_label: str | None = None
    thread_source: str = "ambient"
    continuation_mode: str = "open_thread"
    continue_message: str | None = None
    item_count: int
    pending_notification_count: int
    queued_insight_count: int
    recent_intervention_count: int
    latest_updated_at: str | None = None
    primary_surface: str
    surfaces: list[str]
    summary: str
    open_thread_available: bool


class ObserverContinuityRecoveryActionResponse(BaseModel):
    id: str
    kind: str
    label: str
    detail: str
    status: str
    surface: str
    route: str | None = None
    repair_hint: str | None = None
    thread_id: str | None = None
    continue_message: str | None = None
    open_thread_available: bool = False
    boundary_posture: str | None = None
    boundary_scope: str | None = None
    trust_state: str | None = None
    pairing_state: str | None = None
    revocation_state: str | None = None
    device_reach_allowed: bool | None = None
    blocked_reason: str | None = None


class ObserverContinuityResponse(BaseModel):
    daemon: DaemonStatusResponse
    notifications: list[NativeNotificationResponse]
    queued_insights: list[QueuedInsightResponse]
    queued_insight_count: int
    recent_interventions: list[RecentInterventionResponse]
    reach: ObserverReachResponse
    imported_reach: ObserverImportedReachResponse
    source_adapters: ObserverSourceAdapterInventoryResponse
    presence_surfaces: ObserverPresenceInventoryResponse | None = None
    summary: ObserverContinuitySummaryResponse
    threads: list[ObserverContinuityThreadResponse]
    recovery_actions: list[ObserverContinuityRecoveryActionResponse]


class InterventionFeedbackRequest(BaseModel):
    feedback_type: str
    note: str | None = None


class InterventionFeedbackResponse(BaseModel):
    recorded: bool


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


class LocalCaptureAnalysis(BaseModel):
    """Bounded on-device analysis the daemon produced (never image bytes).

    Only on-device Apple Vision is accepted: the cloud-backed ``codex-local``
    daemon provider was removed by operator decision (ADR-035, 2026-11-13).
    """

    model_config = ConfigDict(extra="forbid")

    provider: Literal["apple-vision"]
    activity: str | None = Field(default=None, max_length=64)
    project: str | None = Field(default=None, max_length=256)
    summary: str | None = Field(default=None, max_length=512)
    details: list[Annotated[str, Field(max_length=256)]] = Field(default_factory=list, max_length=16)
    text: str | None = Field(default=None, max_length=8 * 1024)


class LocalCaptureUploadRequest(BaseModel):
    """One daemon capture: bytes are sniffed server-side, never trusted."""

    model_config = ConfigDict(extra="forbid")

    capture_id: str = Field(min_length=8, max_length=128)
    app_name: str = Field(min_length=1, max_length=512)
    window_title: str = Field(default="", max_length=2048)
    captured_at: datetime
    content_base64: str = Field(min_length=1)
    local_analysis: LocalCaptureAnalysis | None = None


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
        semantic_analysis_needs_reanalysis,
        semantic_analysis_error_from_details,
        semantic_analysis_from_details,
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


@router.get("/observer/daemon-status", response_model=DaemonStatusResponse)
async def daemon_status(request: Request):
    """Return daemon connectivity status based on heartbeat timestamp."""
    owner_principal_id, operator_session_id = _require_authenticated_operator_binding(request)
    return await _daemon_status_payload(
        owner_principal_id=owner_principal_id,
        operator_session_id=operator_session_id,
    )


def _continuity_surface(
    *,
    latest_outcome: str | None,
    transport: str | None,
    policy_action: str | None,
) -> str:
    normalized_outcome = latest_outcome or ""
    normalized_action = policy_action or ""
    if transport == "native_notification" or normalized_outcome.startswith("notification_"):
        return "native_notification"
    if normalized_action == "bundle" or normalized_outcome.startswith("bundle") or normalized_outcome == "queued":
        return "bundle_queue"
    if normalized_outcome == "failed":
        return "delivery_failed"
    return "browser"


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


def _thread_label(thread_id: str | None, session_titles: dict[str, str]) -> str | None:
    if not thread_id:
        return None
    return session_titles.get(thread_id)


def _continuity_timestamp(value: str | None) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _continuity_surface_priority(surface: str | None) -> int:
    if surface == "reach":
        return 0
    if surface == "source_adapter":
        return 1
    if surface == "imported_reach":
        return 2
    if surface == "native_notification":
        return 3
    if surface == "bundle_queue":
        return 4
    if surface == "delivery_failed":
        return 5
    return 6


_IMPORTED_REACH_FAMILY_DEFS: tuple[tuple[str, str], ...] = (
    ("toolset_presets", "toolsets"),
    ("context_packs", "context packs"),
    ("browser_providers", "browser providers"),
    ("automation_triggers", "automation triggers"),
    ("messaging_connectors", "messaging"),
    ("speech_profiles", "speech"),
    ("node_adapters", "node adapters"),
    ("canvas_outputs", "canvas outputs"),
    ("workflow_runtimes", "workflow runtimes"),
    ("channel_adapters", "channel adapters"),
    ("observer_definitions", "observer sources"),
)

_PRESENCE_CONTRIBUTION_TYPES = {
    "browser_providers",
    "channel_adapters",
    "messaging_connectors",
    "node_adapters",
    "observer_definitions",
}


def _extension_contribution_active(contribution: dict[str, Any]) -> bool:
    health = contribution.get("health")
    health_state = health.get("state") if isinstance(health, dict) else ""
    status = str(contribution.get("status") or health_state or "").strip().lower()
    if contribution.get("loaded") is False:
        return False
    if contribution.get("enabled") is False:
        return False
    if isinstance(health, dict):
        if health.get("enabled") is False:
            return False
        if health.get("configured") is False:
            return False
    if contribution.get("configured") is False:
        return False
    return status not in {
        "planned",
        "requires_config",
        "invalid",
        "invalid_config",
        "overridden",
        "disabled",
        "unloaded",
    }


def _observer_imported_reach_payload() -> dict[str, Any]:
    from src.extensions.lifecycle import list_extensions

    payload = list_extensions()
    extensions = [
        item
        for item in payload.get("extensions", [])
        if isinstance(item, dict)
    ]
    families: list[dict[str, Any]] = []

    for family_type, label in _IMPORTED_REACH_FAMILY_DEFS:
        entries: list[dict[str, Any]] = []
        for extension in extensions:
            contributions = extension.get("contributions")
            if not isinstance(contributions, list):
                continue
            for contribution in contributions:
                if not isinstance(contribution, dict):
                    continue
                if str(contribution.get("type") or "") != family_type:
                    continue
                entries.append(
                    {
                        "package_label": str(extension.get("display_name") or extension.get("id") or ""),
                        "contribution": contribution,
                    }
                )

        if not entries:
            continue

        active_entries = [
            item
            for item in entries
            if _extension_contribution_active(item["contribution"])
        ]
        ready = 0
        attention = 0
        approval = 0
        packages = sorted(
            {
                str(item["package_label"])
                for item in entries
                if str(item["package_label"]).strip()
            }
        )
        for item in entries:
            contribution = item["contribution"]
            health = contribution.get("health")
            health_state = health.get("state") if isinstance(health, dict) else ""
            status = str(contribution.get("status") or health_state or "").strip().lower()
            permission_profile = contribution.get("permission_profile")
            if _extension_contribution_active(contribution) and (
                (bool(health.get("ready")) if isinstance(health, dict) else False)
                or status in {"ready", "active"}
            ):
                ready += 1
            if status in {
                "degraded",
                "invalid",
                "invalid_config",
                "requires_config",
                "planned",
                "overridden",
            } or (
                isinstance(permission_profile, dict)
                and str(permission_profile.get("status") or "") == "missing_permissions"
            ):
                attention += 1
            if (
                isinstance(permission_profile, dict)
                and bool(permission_profile.get("requires_approval"))
            ) or str(contribution.get("approval_behavior") or "") == "always":
                approval += 1

        families.append(
            {
                "type": family_type,
                "label": label,
                "total": len(active_entries),
                "installed": len(entries),
                "ready": ready,
                "attention": attention,
                "approval": approval,
                "packages": packages,
            }
        )

    return {
        "summary": {
            "family_count": len(families),
            "active_family_count": sum(1 for item in families if int(item.get("total") or 0) > 0),
            "attention_family_count": sum(1 for item in families if int(item.get("attention") or 0) > 0),
            "approval_family_count": sum(1 for item in families if int(item.get("approval") or 0) > 0),
        },
        "families": families,
    }


def _observer_source_adapter_payload() -> dict[str, Any]:
    from src.extensions.source_operations import list_source_adapter_inventory

    inventory = list_source_adapter_inventory()
    adapters = [
        {
            "name": str(item.get("name") or ""),
            "provider": str(item.get("provider") or ""),
            "source_kind": str(item.get("source_kind") or ""),
            "authenticated": bool(item.get("authenticated")),
            "runtime_state": str(item.get("runtime_state") or "unknown"),
            "adapter_state": str(item.get("adapter_state") or "unknown"),
            "contracts": [
                str(contract)
                for contract in item.get("contracts", [])
                if isinstance(contract, str) and contract.strip()
            ],
            "degraded_reason": str(item.get("degraded_reason") or "").strip() or None,
            "next_best_sources": [
                {
                    "name": str(candidate.get("name") or ""),
                    "reason": str(candidate.get("reason") or ""),
                    "description": str(candidate.get("description") or ""),
                }
                for candidate in item.get("next_best_sources", [])
                if isinstance(candidate, dict)
            ],
        }
        for item in inventory.get("adapters", [])
        if isinstance(item, dict)
    ]
    authenticated_adapters = [item for item in adapters if item["authenticated"]]
    return {
        "summary": {
            "adapter_count": len(adapters),
            "ready_adapter_count": sum(1 for item in adapters if item["adapter_state"] == "ready"),
            "degraded_adapter_count": sum(1 for item in adapters if item["adapter_state"] != "ready"),
            "authenticated_adapter_count": len(authenticated_adapters),
            "authenticated_ready_adapter_count": sum(1 for item in authenticated_adapters if item["adapter_state"] == "ready"),
            "authenticated_degraded_adapter_count": sum(1 for item in authenticated_adapters if item["adapter_state"] != "ready"),
        },
        "adapters": adapters,
    }


def _presence_surface_status(contribution: dict[str, Any]) -> str:
    health = contribution.get("health")
    health_state = health.get("state") if isinstance(health, dict) else ""
    return str(contribution.get("status") or health_state or "unknown").strip().lower() or "unknown"


def _presence_surface_attention(contribution: dict[str, Any]) -> bool:
    permission_profile = contribution.get("permission_profile")
    status = _presence_surface_status(contribution)
    return status in {
        "degraded",
        "disabled",
        "invalid",
        "invalid_config",
        "overridden",
        "planned",
        "requires_config",
    } or (
        isinstance(permission_profile, dict)
        and str(permission_profile.get("status") or "") == "missing_permissions"
    )


def _presence_surface_ready(contribution: dict[str, Any]) -> bool:
    health = contribution.get("health")
    status = _presence_surface_status(contribution)
    return _extension_contribution_active(contribution) and (
        (bool(health.get("ready")) if isinstance(health, dict) else False)
        or status in {"ready", "active", "connected", "loaded", "enabled"}
    )


def _presence_surface_kind(contribution_type: str) -> str:
    return {
        "channel_adapters": "channel_adapter",
        "messaging_connectors": "messaging_connector",
        "node_adapters": "node_adapter",
        "browser_providers": "browser_provider",
        "observer_definitions": "observer_definition",
    }.get(contribution_type, contribution_type)


def _presence_surface_label(contribution: dict[str, Any]) -> str:
    contribution_type = str(contribution.get("type") or "")
    name = str(contribution.get("name") or "").strip()
    if contribution_type == "browser_providers":
        return name or "browser provider"
    if contribution_type == "channel_adapters":
        transport = str(contribution.get("transport") or "channel").replace("_", " ")
        return name or f"{transport} channel"
    if contribution_type == "messaging_connectors":
        platform = str(contribution.get("platform") or "messaging").replace("_", " ")
        return name or f"{platform} messaging"
    if contribution_type == "observer_definitions":
        source_type = str(contribution.get("source_type") or "observer").replace("_", " ")
        return name or f"{source_type} observer"
    if contribution_type == "node_adapters":
        return name or "node adapter"
    return name or contribution_type.replace("_", " ")


def _presence_surface_detail(contribution: dict[str, Any], *, package_label: str) -> str:
    contribution_type = str(contribution.get("type") or "")
    label = _presence_surface_label(contribution)
    status = _presence_surface_status(contribution).replace("_", " ")
    if contribution_type == "channel_adapters":
        transport = str(contribution.get("transport") or "channel").replace("_", " ")
        return f"{package_label} exposes {label} for {transport} delivery ({status})."
    if contribution_type == "messaging_connectors":
        platform = str(contribution.get("platform") or "messaging").replace("_", " ")
        return f"{package_label} exposes {label} on {platform} ({status})."
    if contribution_type == "observer_definitions":
        source_type = str(contribution.get("source_type") or "observer").replace("_", " ")
        return f"{package_label} adds {label} for {source_type} observation ({status})."
    if contribution_type == "browser_providers":
        return f"{package_label} exposes {label} for packaged browser reach ({status})."
    if contribution_type == "node_adapters":
        return f"{package_label} adds {label} for companion execution or device reach ({status})."
    return f"{package_label} exposes {label} ({status})."


def _presence_surface_repair_hint(contribution: dict[str, Any]) -> str | None:
    status = _presence_surface_status(contribution)
    contribution_type = str(contribution.get("type") or "")
    if status in {"ready", "active", "connected", "loaded", "enabled"}:
        return None
    if status == "requires_config":
        return "Finish connector configuration in the operator surface before routing follow-through here."
    if status == "planned":
        return "Enable the packaged contribution and confirm its runtime prerequisites in the operator surface."
    if status == "overridden":
        return "Inspect the competing packaged contribution that currently owns this surface."
    if status == "disabled":
        return "Re-enable this packaged contribution in extension lifecycle state."
    if contribution_type == "channel_adapters":
        return "Inspect channel routing and extension diagnostics in the operator surface."
    if contribution_type == "browser_providers":
        return "Inspect browser provider diagnostics and remote-browser prerequisites in the operator surface."
    if contribution_type == "observer_definitions":
        return "Inspect observer package state and manifest diagnostics in the operator surface."
    if contribution_type == "node_adapters":
        return "Inspect node-adapter diagnostics and daemon prerequisites in the operator surface."
    return "Inspect extension diagnostics and runtime prerequisites in the operator surface."


def _presence_surface_follow_up_prompt(contribution: dict[str, Any]) -> str | None:
    contribution_type = str(contribution.get("type") or "")
    if contribution_type not in {"channel_adapters", "messaging_connectors"}:
        return None
    if not _presence_surface_ready(contribution):
        return None
    if not _presence_surface_allows_follow_up(_presence_surface_boundary_pairing_fields(contribution, kind=_presence_surface_kind(contribution_type))):
        return None
    label = _presence_surface_label(contribution)
    return (
        f"Plan guarded follow-through for {label}. Confirm the audience, target reference, "
        "channel scope, and approval boundaries before acting."
    )


def _record_mapping(value: Any, *keys: str) -> dict[str, Any]:
    for key in keys:
        candidate = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
        if isinstance(candidate, dict):
            return candidate
    return {}


def _record_string(value: Any, *keys: str) -> str | None:
    for key in keys:
        candidate = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
        if isinstance(candidate, list):
            parts = [str(item).strip() for item in candidate if str(item).strip()]
            if parts:
                return ", ".join(parts)
    return None


def _record_bool(value: Any, *keys: str) -> bool | None:
    for key in keys:
        candidate = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
        if isinstance(candidate, bool):
            return candidate
    return None


def _presence_surface_boundary_pairing_fields(source: Any, *, kind: str) -> dict[str, Any]:
    boundary = _record_mapping(source, "boundary", "channel_boundary", "trust_boundary")
    pairing = _record_mapping(source, "pairing", "device_pairing")
    revocation = _record_mapping(source, "revocation", "device_revocation")
    pairing_state = (
        _record_string(source, "pairing_state", "device_pairing_state")
        or _record_string(pairing, "state", "status")
    )
    revocation_state = (
        _record_string(source, "revocation_state", "device_revocation_state")
        or _record_string(revocation, "state", "status")
    )
    trust_state = (
        _record_string(source, "trust_state")
        or _record_string(boundary, "trust_state", "trust", "state")
    )
    revoked_flag = _record_bool(source, "revoked", "device_revoked")
    paired_flag = _record_bool(source, "paired", "device_paired")
    requires_pairing = (
        _record_bool(source, "requires_pairing", "pairing_required")
        or _record_bool(pairing, "required", "requires_pairing")
        or False
    )
    normalized_pairing = str(pairing_state or "").strip().lower()
    normalized_revocation = str(revocation_state or "").strip().lower()
    revoked = bool(revoked_flag) or normalized_revocation in {"revoked", "revocation_active", "blocked_revoked"}
    paired = paired_flag
    if paired is None and normalized_pairing:
        if normalized_pairing in {"paired", "trusted", "linked", "active", "verified"}:
            paired = True
        elif normalized_pairing in {"unpaired", "not_paired", "requires_pairing", "pairing_required", "revoked"}:
            paired = False
    device_reach_allowed = _record_bool(source, "device_reach_allowed", "reach_allowed")
    blocked_reason = _record_string(source, "blocked_reason", "device_blocked_reason")
    if revoked:
        device_reach_allowed = False
        blocked_reason = blocked_reason or "device pairing was revoked"
    elif paired is False or normalized_pairing in {"unpaired", "not_paired", "requires_pairing", "pairing_required"}:
        device_reach_allowed = False
        blocked_reason = blocked_reason or "device is not paired"
    elif str(trust_state or "").strip().lower() in {"untrusted", "not_trusted", "revoked", "staged"}:
        device_reach_allowed = False
        blocked_reason = blocked_reason or "trusted live reach is not confirmed"
    elif kind in {"messaging_connector", "node_adapter"} and paired is not True:
        pairing_state = pairing_state or "unreported"
        requires_pairing = True
        device_reach_allowed = False
        blocked_reason = blocked_reason or "live pairing is not confirmed"

    return {
        "boundary_posture": (
            _record_string(source, "boundary_posture", "channel_boundary_posture", "trust_boundary_posture")
            or _record_string(boundary, "posture", "status", "state")
        ),
        "boundary_scope": (
            _record_string(source, "boundary_scope", "channel_boundary", "trust_boundary_scope")
            or _record_string(boundary, "scope", "name", "boundary")
        ),
        "trust_state": trust_state,
        "pairing_state": pairing_state,
        "revocation_state": revocation_state,
        "paired": paired,
        "revoked": revoked,
        "requires_pairing": bool(requires_pairing),
        "device_reach_allowed": device_reach_allowed,
        "blocked_reason": blocked_reason,
    }


def _presence_surface_allows_follow_up(surface: dict[str, Any]) -> bool:
    if surface.get("device_reach_allowed") is False:
        return False
    if bool(surface.get("revoked")):
        return False
    pairing_state = str(surface.get("pairing_state") or "").strip().lower()
    if pairing_state in {"unpaired", "not_paired", "requires_pairing", "pairing_required", "revoked"}:
        return False
    revocation_state = str(surface.get("revocation_state") or "").strip().lower()
    if revocation_state in {"revoked", "revocation_active", "blocked_revoked"}:
        return False
    return True


def _browser_provider_surface_detail(item: Any, *, package_label: str) -> str:
    provider_kind = str(getattr(item, "provider_kind", "") or "browser").replace("_", " ")
    runtime_state = str(getattr(item, "runtime_state", "") or "unknown").replace("_", " ")
    name = str(getattr(item, "name", "") or "browser provider")
    if str(getattr(item, "runtime_state", "") or "") == "staged_local_fallback":
        return (
            f"{package_label} exposes {name} as a {provider_kind} browser provider, "
            "but remote browser reach still falls back to the local runtime."
        )
    return f"{package_label} exposes {name} as a {provider_kind} browser provider ({runtime_state})."


def _browser_provider_surface_repair_hint(item: Any) -> str | None:
    runtime_state = str(getattr(item, "runtime_state", "") or "")
    if runtime_state == "ready":
        return None
    if runtime_state == "requires_config":
        return "Finish browser provider configuration before routing browser-assisted follow-through here."
    if runtime_state == "disabled":
        return "Re-enable this browser provider in extension lifecycle state."
    if runtime_state == "staged_local_fallback":
        return "Inspect remote browser transport prerequisites before relying on this packaged browser reach."
    return "Inspect browser provider diagnostics and runtime prerequisites in the operator surface."


def _browser_provider_follow_up_prompt(item: Any) -> str | None:
    if not bool(getattr(item, "selected", False)):
        return None
    runtime_state = str(getattr(item, "runtime_state", "") or "")
    if runtime_state not in {"ready", "staged_local_fallback"}:
        return None
    name = str(getattr(item, "name", "") or "browser provider")
    if runtime_state == "staged_local_fallback":
        return (
            f"Plan guarded browser-assisted follow-through via {name}. Remote browser reach still falls back "
            "to the local runtime, so confirm the target page, authentication boundary, and fallback expectations before acting."
        )
    return (
        f"Plan guarded browser-assisted follow-through via {name}. Confirm the target page, "
        "authentication boundary, and fallback expectations before acting."
    )


def _node_adapter_surface_detail(item: Any, *, package_label: str) -> str:
    name = str(getattr(item, "name", "") or "node adapter")
    adapter_kind = str(getattr(item, "adapter_kind", "") or "companion").replace("_", " ")
    runtime_state = str(getattr(item, "runtime_state", "") or "unknown").replace("_", " ")
    pairing = getattr(item, "pairing", {})
    if not isinstance(pairing, dict):
        pairing = {}
    last_seen = pairing.get("last_seen_at") or "never"
    spool_count = pairing.get("spool_count") or 0
    recovery = pairing.get("recovery_state") or "idle"
    degraded = pairing.get("degraded_state")
    detail = (
        f"{package_label} adds {name} for {adapter_kind} device or companion reach "
        f"({runtime_state}; last seen {last_seen}; spool {spool_count}; recovery {recovery})."
    )
    return f"{detail} Degraded: {degraded}." if degraded else detail


def _node_adapter_surface_repair_hint(item: Any) -> str | None:
    runtime_state = str(getattr(item, "runtime_state", "") or "")
    if runtime_state in {"staged_link", "staged_canvas"}:
        return None
    if runtime_state == "requires_config":
        return "Finish node-adapter configuration before routing companion or device follow-through here."
    if runtime_state == "disabled":
        return "Re-enable this node adapter in extension lifecycle state."
    return "Inspect node-adapter diagnostics and daemon prerequisites in the operator surface."


def _node_adapter_follow_up_prompt(item: Any) -> str | None:
    if str(getattr(item, "runtime_state", "") or "") not in {"staged_link", "staged_canvas"}:
        return None
    name = str(getattr(item, "name", "") or "node adapter")
    return (
        f"Plan guarded companion follow-through via {name}. Confirm the target device or canvas scope, "
        "execution boundary, and approval posture before acting."
    )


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


def _summarize_thread_surfaces(surfaces: list[str]) -> str:
    labels = [surface.replace("_", " ") for surface in surfaces]
    if not labels:
        return "ambient follow-up"
    if len(labels) == 1:
        return labels[0]
    return ", ".join(labels[:-1]) + f", and {labels[-1]}"


def _build_continuity_threads(
    *,
    notifications: list[dict[str, Any]],
    queued_insights: list[dict[str, Any]],
    recent_interventions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}

    def ensure_bucket(
        *,
        thread_id: str | None,
        thread_label: str | None,
        thread_source: str | None,
        continuation_mode: str | None,
        continue_message: str | None,
        created_at: str | None,
        surface: str,
    ) -> dict[str, Any]:
        key = thread_id or "ambient"
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "id": f"thread:{key}",
                "thread_id": thread_id,
                "thread_label": thread_label,
                "thread_source": thread_source or "ambient",
                "continuation_mode": continuation_mode or "open_thread",
                "continue_message": continue_message,
                "item_count": 0,
                "pending_notification_count": 0,
                "queued_insight_count": 0,
                "recent_intervention_count": 0,
                "latest_updated_at": created_at,
                "primary_surface": surface,
                "surfaces": [],
                "open_thread_available": bool(thread_id),
            }
            buckets[key] = bucket
        if thread_label and not bucket.get("thread_label"):
            bucket["thread_label"] = thread_label
        if thread_source and bucket.get("thread_source") == "ambient":
            bucket["thread_source"] = thread_source
        if continuation_mode and bucket.get("continuation_mode") == "open_thread":
            bucket["continuation_mode"] = continuation_mode
        if continue_message and not bucket.get("continue_message"):
            bucket["continue_message"] = continue_message
        if thread_id and not bucket.get("thread_id"):
            bucket["thread_id"] = thread_id
            bucket["open_thread_available"] = True
        if created_at and (
            bucket.get("latest_updated_at") is None
            or _continuity_timestamp(created_at) > _continuity_timestamp(bucket.get("latest_updated_at"))
        ):
            bucket["latest_updated_at"] = created_at
        if surface not in bucket["surfaces"]:
            bucket["surfaces"].append(surface)
        if _continuity_surface_priority(surface) < _continuity_surface_priority(bucket.get("primary_surface")):
            bucket["primary_surface"] = surface
        return bucket

    for item in notifications:
        bucket = ensure_bucket(
            thread_id=item.get("thread_id") or item.get("session_id"),
            thread_label=item.get("thread_label"),
            thread_source=item.get("thread_source"),
            continuation_mode=item.get("continuation_mode"),
            continue_message=item.get("resume_message"),
            created_at=item.get("created_at"),
            surface="native_notification",
        )
        bucket["item_count"] += 1
        bucket["pending_notification_count"] += 1

    for item in queued_insights:
        bucket = ensure_bucket(
            thread_id=item.get("thread_id") or item.get("session_id"),
            thread_label=item.get("thread_label"),
            thread_source=item.get("thread_source"),
            continuation_mode=item.get("continuation_mode"),
            continue_message=item.get("resume_message"),
            created_at=item.get("created_at"),
            surface="bundle_queue",
        )
        bucket["item_count"] += 1
        bucket["queued_insight_count"] += 1

    for item in recent_interventions:
        bucket = ensure_bucket(
            thread_id=item.get("thread_id") or item.get("session_id"),
            thread_label=item.get("thread_label"),
            thread_source=item.get("thread_source"),
            continuation_mode=item.get("continuation_mode"),
            continue_message=item.get("resume_message"),
            created_at=item.get("updated_at"),
            surface=str(item.get("continuity_surface") or "browser"),
        )
        bucket["item_count"] += 1
        bucket["recent_intervention_count"] += 1

    threads = list(buckets.values())
    for bucket in threads:
        bucket["surfaces"] = sorted(
            bucket["surfaces"],
            key=lambda value: (_continuity_surface_priority(value), value),
        )
        thread_name = bucket.get("thread_label") or (
            f"thread {str(bucket['thread_id'])[:6]}" if bucket.get("thread_id") else "ambient follow-up"
        )
        bucket["summary"] = (
            f"{bucket['item_count']} continuity item"
            f"{'' if bucket['item_count'] == 1 else 's'} across {_summarize_thread_surfaces(bucket['surfaces'])} for {thread_name}."
        )

    return sorted(
        threads,
        key=lambda item: (
            -int(item.get("pending_notification_count", 0)),
            -int(item.get("queued_insight_count", 0)),
            -int(item.get("recent_intervention_count", 0)),
            -int(item.get("item_count", 0)),
            -_continuity_timestamp(item.get("latest_updated_at")).timestamp(),
        ),
    )


def _build_continuity_recovery_actions(
    *,
    route_statuses: list[dict[str, Any]],
    imported_reach: dict[str, Any],
    source_adapters: dict[str, Any],
    presence_surfaces: dict[str, Any],
    threads: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for route in route_statuses:
        status = str(route.get("status") or "")
        if status == "ready":
            continue
        label = f"Repair {route.get('label') or str(route.get('route') or 'reach route').replace('_', ' ')}"
        actions.append({
            "id": f"route:{route.get('route')}",
            "kind": "reach_repair",
            "label": label,
            "detail": str(route.get("summary") or ""),
            "status": status,
            "surface": "reach",
            "route": route.get("route"),
            "repair_hint": route.get("repair_hint"),
            "thread_id": None,
            "continue_message": None,
            "open_thread_available": False,
        })

    for adapter in source_adapters.get("adapters", []):
        if not isinstance(adapter, dict):
            continue
        if str(adapter.get("adapter_state") or "unknown") == "ready":
            continue
        next_best_sources = [
            str(item.get("name") or "")
            for item in adapter.get("next_best_sources", [])
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        degraded_reason = str(adapter.get("degraded_reason") or "").strip()
        detail = (
            f"{adapter.get('provider') or 'provider'} adapter is "
            f"{str(adapter.get('adapter_state') or 'unknown').replace('_', ' ')}"
        )
        if degraded_reason:
            detail += f" ({degraded_reason})"
        detail += "."
        actions.append({
            "id": f"source:{adapter.get('name')}",
            "kind": "source_adapter_repair",
            "label": f"Restore source adapter {adapter.get('name')}",
            "detail": detail,
            "status": str(adapter.get("adapter_state") or "unknown"),
            "surface": "source_adapter",
            "route": None,
            "repair_hint": (
                f"Next best: {', '.join(next_best_sources[:2])}."
                if next_best_sources
                else "Inspect the typed source adapter inventory and runtime bridge."
            ),
            "thread_id": None,
            "continue_message": None,
            "open_thread_available": False,
        })

    for family in imported_reach.get("families", []):
        if not isinstance(family, dict):
            continue
        attention = int(family.get("attention") or 0)
        if attention <= 0:
            continue
        packages = [
            str(item)
            for item in family.get("packages", [])
            if isinstance(item, str) and item.strip()
        ]
        package_count = len(packages)
        actions.append({
            "id": f"imported:{family.get('type')}",
            "kind": "imported_reach_attention",
            "label": f"Review imported {family.get('label')}",
            "detail": (
                f"{attention} imported contribution"
                f"{'' if attention == 1 else 's'} need attention"
                f"{f' across {package_count} package' if package_count else ''}"
                f"{'' if package_count == 1 else 's' if package_count else ''}."
            ),
            "status": "attention",
            "surface": "imported_reach",
            "route": None,
            "repair_hint": (
                f"Inspect {', '.join(packages[:2])} in the operator surface."
                if packages
                else "Inspect imported capability reach in the operator surface."
            ),
            "thread_id": None,
            "continue_message": None,
            "open_thread_available": False,
        })

    for presence_surface in presence_surfaces.get("surfaces", []):
        if not isinstance(presence_surface, dict):
            continue
        if bool(presence_surface.get("attention")):
            boundary_pairing = {
                "boundary_posture": presence_surface.get("boundary_posture"),
                "boundary_scope": presence_surface.get("boundary_scope"),
                "trust_state": presence_surface.get("trust_state"),
                "pairing_state": presence_surface.get("pairing_state"),
                "revocation_state": presence_surface.get("revocation_state"),
                "device_reach_allowed": presence_surface.get("device_reach_allowed"),
                "blocked_reason": presence_surface.get("blocked_reason"),
            }
            actions.append({
                "id": f"presence:{presence_surface.get('id')}",
                "kind": "presence_repair",
                "label": f"Review presence surface {presence_surface.get('label')}",
                "detail": str(presence_surface.get("detail") or ""),
                "status": str(presence_surface.get("status") or "attention"),
                "surface": "presence",
                "route": str(presence_surface.get("kind") or "") or None,
                "repair_hint": presence_surface.get("repair_hint"),
                "thread_id": None,
                "continue_message": None,
                "open_thread_available": False,
                **boundary_pairing,
            })
            continue
        if (
            str(presence_surface.get("kind") or "") in {"channel_adapter", "messaging_connector", "browser_provider", "node_adapter"}
            and bool(presence_surface.get("follow_up_prompt"))
            and _presence_surface_allows_follow_up(presence_surface)
        ):
            boundary_pairing = {
                "boundary_posture": presence_surface.get("boundary_posture"),
                "boundary_scope": presence_surface.get("boundary_scope"),
                "trust_state": presence_surface.get("trust_state"),
                "pairing_state": presence_surface.get("pairing_state"),
                "revocation_state": presence_surface.get("revocation_state"),
                "device_reach_allowed": presence_surface.get("device_reach_allowed"),
                "blocked_reason": presence_surface.get("blocked_reason"),
            }
            actions.append({
                "id": f"presence-follow:{presence_surface.get('id')}",
                "kind": "presence_follow_up",
                "label": f"Plan follow-up via {presence_surface.get('label')}",
                "detail": str(presence_surface.get("detail") or ""),
                "status": "ready",
                "surface": "presence",
                "route": str(presence_surface.get("kind") or "") or None,
                "repair_hint": presence_surface.get("follow_up_hint"),
                "thread_id": None,
                "continue_message": presence_surface.get("follow_up_prompt"),
                "open_thread_available": False,
                **boundary_pairing,
            })

    for thread in threads:
        thread_name = thread.get("thread_label") or (
            f"thread {str(thread['thread_id'])[:6]}" if thread.get("thread_id") else "ambient follow-up"
        )
        actions.append({
            "id": f"followup:{thread['id']}",
            "kind": "thread_follow_up",
            "label": f"Continue {thread_name}",
            "detail": thread["summary"],
            "status": "actionable",
            "surface": thread.get("primary_surface") or "browser",
            "route": None,
            "repair_hint": None,
            "thread_id": thread.get("thread_id"),
            "continue_message": thread.get("continue_message"),
            "open_thread_available": bool(thread.get("thread_id")),
        })

    return sorted(
        actions,
        key=lambda item: (
            0 if item["kind"] == "reach_repair" else
            1 if item["kind"] == "source_adapter_repair" else
            2 if item["kind"] == "presence_repair" else
            3 if item["kind"] == "imported_reach_attention" else
            4 if item["kind"] == "thread_follow_up" else
            5,
            _continuity_surface_priority(item.get("surface")),
            item["label"],
        ),
    )[:8]


def _build_continuity_summary(
    *,
    notifications: list[dict[str, Any]],
    queued_insights: list[dict[str, Any]],
    recent_interventions: list[dict[str, Any]],
    route_statuses: list[dict[str, Any]],
    imported_reach: dict[str, Any],
    source_adapters: dict[str, Any],
    presence_surfaces: dict[str, Any],
    threads: list[dict[str, Any]],
) -> dict[str, Any]:
    degraded_routes = [item for item in route_statuses if str(item.get("status") or "") != "ready"]
    degraded_source_adapters = [
        item
        for item in source_adapters.get("adapters", [])
        if isinstance(item, dict) and str(item.get("adapter_state") or "unknown") != "ready"
    ]
    attention_families = [
        item
        for item in imported_reach.get("families", [])
        if isinstance(item, dict) and int(item.get("attention") or 0) > 0
    ]
    attention_presence_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict) and bool(item.get("attention"))
    ]
    paired_presence_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict)
        and (
            item.get("paired") is True
            or str(item.get("pairing_state") or "").strip().lower() in {"paired", "trusted", "linked", "active", "verified"}
        )
    ]
    unpaired_presence_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict)
        and (
            item.get("paired") is False
            or str(item.get("pairing_state") or "").strip().lower() in {
                "unpaired",
                "not_paired",
                "requires_pairing",
                "pairing_required",
                "revoked",
            }
        )
    ]
    revoked_presence_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict)
        and (
            bool(item.get("revoked"))
            or str(item.get("revocation_state") or "").strip().lower() in {
                "revoked",
                "revocation_active",
                "blocked_revoked",
            }
        )
    ]
    blocked_device_surfaces = [
        item
        for item in presence_surfaces.get("surfaces", [])
        if isinstance(item, dict) and item.get("device_reach_allowed") is False
    ]
    ambient_item_count = sum(
        int(item.get("item_count", 0))
        for item in threads
        if not item.get("thread_id")
    )
    continuity_health = "ready"
    primary_surface = "browser"
    recommended_focus: str | None = None

    if degraded_routes:
        top_route = sorted(
            degraded_routes,
            key=lambda item: (
                0 if item.get("status") == "unavailable" else 1,
                str(item.get("label") or ""),
            ),
        )[0]
        continuity_health = "degraded" if top_route.get("status") == "unavailable" else "attention"
        primary_surface = "reach"
        recommended_focus = str(top_route.get("label") or "reach recovery")
    elif degraded_source_adapters:
        lead_adapter = degraded_source_adapters[0]
        continuity_health = "attention"
        primary_surface = "source_adapter"
        recommended_focus = str(lead_adapter.get("name") or "source adapter recovery")
    elif attention_presence_surfaces:
        lead_surface = attention_presence_surfaces[0]
        continuity_health = "attention"
        primary_surface = "presence"
        recommended_focus = str(lead_surface.get("label") or "presence surface review")
    elif attention_families:
        lead_family = attention_families[0]
        continuity_health = "attention"
        primary_surface = "imported_reach"
        recommended_focus = str(lead_family.get("label") or "imported reach review")
    elif threads:
        lead_thread = threads[0]
        continuity_health = "attention"
        primary_surface = str(lead_thread.get("primary_surface") or "browser")
        recommended_focus = str(
            lead_thread.get("thread_label")
            or (f"thread {str(lead_thread['thread_id'])[:6]}" if lead_thread.get("thread_id") else "ambient follow-up")
        )

    return {
        "continuity_health": continuity_health,
        "primary_surface": primary_surface,
        "recommended_focus": recommended_focus,
        "actionable_thread_count": len(threads),
        "ambient_item_count": ambient_item_count,
        "pending_notification_count": len(notifications),
        "queued_insight_count": len(queued_insights),
        "recent_intervention_count": len(recent_interventions),
        "degraded_route_count": len(degraded_routes),
        "degraded_source_adapter_count": len(degraded_source_adapters),
        "attention_family_count": len(attention_families),
        "presence_surface_count": int(presence_surfaces.get("summary", {}).get("surface_count") or 0),
        "attention_presence_surface_count": len(attention_presence_surfaces),
        "paired_presence_surface_count": len(paired_presence_surfaces),
        "unpaired_presence_surface_count": len(unpaired_presence_surfaces),
        "revoked_presence_surface_count": len(revoked_presence_surfaces),
        "blocked_device_surface_count": len(blocked_device_surfaces),
    }


def _continuation_mode(thread_id: str | None) -> str:
    return "resume_thread" if thread_id else "open_thread"


def _notification_payload(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    payload = getattr(item, "__dict__", None)
    if isinstance(payload, dict):
        return dict(payload)
    raise TypeError("notification payload is not serializable")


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
    from src.guardian.feedback import guardian_feedback_repository
    from src.observer.insight_queue import insight_queue

    notifications = [
        _notification_payload(item)
        for item in await native_notification_queue.list(
            owner_principal_id=owner_principal_id,
            operator_session_id=operator_session_id,
        )
    ]
    queued_insights = await insight_queue.peek_all()
    recent_interventions = await guardian_feedback_repository.list_recent(
        limit=8,
        owner_principal_id=owner_principal_id,
        original_root_id=operator_session_id,
    )
    recent_interventions = [
        item
        for item in recent_interventions
        if getattr(item, "intervention_type", None) != "opportunity"
        or (
            bool(owner_principal_id and operator_session_id)
            and getattr(item, "owner_principal_id", None) == owner_principal_id
            and getattr(item, "original_root_id", None) == operator_session_id
        )
    ]
    session_titles = {
        str(session["id"]): str(session.get("title") or "Untitled session")
        for session in await session_manager.list_sessions(
            owner_principal_id=owner_principal_id,
        )
        if isinstance(session, dict) and session.get("id")
    }
    if owner_principal_id is not None:
        owned_session_ids = set(session_titles)
        queued_insights = [
            item
            for item in queued_insights
            if (
                not getattr(item, "session_id", None)
                and not getattr(item, "owner_principal_id", None)
                and not getattr(item, "operator_session_id", None)
            )
            or (
                getattr(item, "owner_principal_id", None) == owner_principal_id
                and (
                    not getattr(item, "operator_session_id", None)
                    or getattr(item, "operator_session_id", None) == operator_session_id
                )
            )
            or (
                getattr(item, "session_id", None) in owned_session_ids
                and not getattr(item, "owner_principal_id", None)
            )
        ]
        recent_interventions = [
            item
            for item in recent_interventions
            if not getattr(item, "session_id", None)
            or getattr(item, "session_id", None) in owned_session_ids
        ]
    intervention_thread_map: dict[str, tuple[str | None, str | None]] = {}
    for item in recent_interventions:
        thread_id = getattr(item, "session_id", None)
        intervention_thread_map[item.id] = (
            thread_id,
            session_titles.get(thread_id) if thread_id else None,
        )
    missing_intervention_ids = {
        str(item.intervention_id)
        for item in queued_insights
        if item.intervention_id
        and not getattr(item, "session_id", None)
        and str(item.intervention_id) not in intervention_thread_map
    }
    for intervention_id in missing_intervention_ids:
        fallback_intervention = await guardian_feedback_repository.get(intervention_id)
        fallback_session_id = getattr(fallback_intervention, "session_id", None) if fallback_intervention else None
        if fallback_intervention is None or not fallback_session_id:
            continue
        intervention_thread_map[intervention_id] = (
            fallback_session_id,
            session_titles.get(fallback_session_id),
        )

    reach_payload = _observer_reach_payload()
    imported_reach_payload = _observer_imported_reach_payload()
    source_adapter_payload = _observer_source_adapter_payload()
    presence_surface_payload = _observer_presence_surface_payload()

    notifications_payload = [
        {
            **item,
            "created_at": _timeline_timestamp(item.get("created_at")),
            "updated_at": _timeline_timestamp(item.get("updated_at") or item.get("created_at")),
            "thread_id": item.get("thread_id") or item.get("session_id"),
            "thread_label": _thread_label(
                str(item.get("thread_id") or item.get("session_id"))
                if item.get("thread_id") or item.get("session_id")
                else None,
                session_titles,
            ),
        }
        for item in notifications
    ]
    queued_insights_payload = [
        {
            "id": item.id,
            "intervention_id": item.intervention_id,
            "content_excerpt": item.content[:157] + "..." if len(item.content) > 160 else item.content,
            "intervention_type": item.intervention_type,
            "urgency": item.urgency,
            "reasoning": item.reasoning,
            "session_id": getattr(item, "session_id", None),
            "thread_id": getattr(item, "session_id", None) or (
                intervention_thread_map.get(item.intervention_id or "", (None, None))[0]
                if item.intervention_id
                else None
            ),
            "thread_label": _thread_label(
                getattr(item, "session_id", None) or (
                    intervention_thread_map.get(item.intervention_id or "", (None, None))[0]
                    if item.intervention_id
                    else None
                ),
                session_titles,
            ) or (
                intervention_thread_map.get(item.intervention_id or "", (None, None))[1]
                if item.intervention_id
                else None
            ),
            "thread_source": (
                "session"
                if getattr(item, "session_id", None)
                else "intervention_session"
                if item.intervention_id and intervention_thread_map.get(item.intervention_id or "", (None, None))[0]
                else "ambient"
            ),
            "continuation_mode": _continuation_mode(
                getattr(item, "session_id", None) or (
                    intervention_thread_map.get(item.intervention_id or "", (None, None))[0]
                    if item.intervention_id
                    else None
                )
            ),
            "resume_message": (
                f"Follow up on this deferred guardian item: "
                f"{item.content[:157] + '...' if len(item.content) > 160 else item.content}"
            ),
            "created_at": _timeline_timestamp(getattr(item, "created_at", None)),
        }
        for item in queued_insights
    ]
    recent_interventions_payload = [
        {
            "id": getattr(item, "id", None),
            "session_id": getattr(item, "session_id", None),
            "intervention_type": getattr(item, "intervention_type", None),
            "content_excerpt": getattr(item, "content_excerpt", "") or "",
            "policy_action": getattr(item, "policy_action", "") or "",
            "policy_reason": getattr(item, "policy_reason", "") or "",
            "delivery_decision": getattr(item, "delivery_decision", None),
            "latest_outcome": getattr(item, "latest_outcome", "") or "",
            "transport": getattr(item, "transport", None),
            "notification_id": getattr(item, "notification_id", None),
            "feedback_type": getattr(item, "feedback_type", None),
            "thread_id": getattr(item, "session_id", None),
            "thread_label": _thread_label(getattr(item, "session_id", None), session_titles),
            "thread_source": "session" if getattr(item, "session_id", None) else "ambient",
            "continuation_mode": _continuation_mode(getattr(item, "session_id", None)),
            "resume_message": (
                f"Continue from this guardian intervention: {getattr(item, 'content_excerpt', None)}"
                if getattr(item, "content_excerpt", None)
                else "Continue from this guardian intervention."
            ),
            "updated_at": _timeline_timestamp(getattr(item, "updated_at", None)),
            "continuity_surface": _continuity_surface(
                latest_outcome=getattr(item, "latest_outcome", None),
                transport=getattr(item, "transport", None),
                policy_action=getattr(item, "policy_action", None),
            ),
        }
        for item in recent_interventions
    ]
    thread_payload = _build_continuity_threads(
        notifications=notifications_payload,
        queued_insights=queued_insights_payload,
        recent_interventions=recent_interventions_payload,
    )
    recovery_actions_payload = _build_continuity_recovery_actions(
        route_statuses=reach_payload["route_statuses"],
        imported_reach=imported_reach_payload,
        source_adapters=source_adapter_payload,
        presence_surfaces=presence_surface_payload,
        threads=thread_payload,
    )
    summary_payload = _build_continuity_summary(
        notifications=notifications_payload,
        queued_insights=queued_insights_payload,
        recent_interventions=recent_interventions_payload,
        route_statuses=reach_payload["route_statuses"],
        imported_reach=imported_reach_payload,
        source_adapters=source_adapter_payload,
        presence_surfaces=presence_surface_payload,
        threads=thread_payload,
    )

    return {
        "daemon": await _daemon_status_payload(
            owner_principal_id=owner_principal_id,
            operator_session_id=operator_session_id,
        ),
        "notifications": notifications_payload,
        "queued_insights": queued_insights_payload,
        "queued_insight_count": len(queued_insights),
        "recent_interventions": recent_interventions_payload,
        "reach": reach_payload,
        "imported_reach": imported_reach_payload,
        "source_adapters": source_adapter_payload,
        "presence_surfaces": presence_surface_payload,
        "summary": summary_payload,
        "threads": thread_payload,
        "recovery_actions": recovery_actions_payload,
    }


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

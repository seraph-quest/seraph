"""Pydantic request and response schemas for the Observer API."""

from datetime import datetime
from typing import Annotated, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field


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

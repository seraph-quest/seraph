"""Strict typed contracts for governed desktop accessibility control (#1315)."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class DesktopActionKind(str, Enum):
    READ_TREE = "read_tree"
    FOCUS = "focus"
    CLICK = "click"
    TYPE_TEXT = "type_text"


MUTATING_ACTIONS: frozenset[DesktopActionKind] = frozenset({
    DesktopActionKind.FOCUS,
    DesktopActionKind.CLICK,
    DesktopActionKind.TYPE_TEXT,
})


class InputLaneState(str, Enum):
    IDLE = "idle"
    HELD = "held"
    REVOKED = "revoked"


class DesktopLedgerStatus(str, Enum):
    RECORDED = "recorded"
    EXECUTED = "executed"
    FAILED = "failed"
    BLOCKED_REVOKED = "blocked_revoked"


class DesktopDriverMode(str, Enum):
    UNCONFIGURED = "unconfigured"
    PAIRED_DAEMON = "paired_daemon"
    FAKE_TEST = "fake_test"


class DesktopControlErrorCode(str, Enum):
    ADAPTER_UNAVAILABLE = "desktop_adapter_unavailable"
    APP_NOT_FOUND = "desktop_app_not_found"
    ACTION_ALREADY_RECORDED = "desktop_action_already_recorded"
    LANE_REVOKED = "desktop_lane_revoked"
    LANE_BUSY = "desktop_lane_busy"
    LANE_OWNER_MISMATCH = "desktop_lane_owner_mismatch"
    CONTROL_DISABLED = "desktop_control_disabled"
    GRANT_DENIED = "desktop_grant_denied"
    GRANT_INVALID = "desktop_grant_invalid"
    APPROVAL_REQUIRED = "desktop_approval_required"
    APPROVAL_MISMATCH = "desktop_approval_mismatch"
    APPROVAL_EXPIRED = "desktop_approval_expired"
    APPROVAL_REPLAYED = "desktop_approval_replayed"
    APPROVAL_SECRET_UNAVAILABLE = "desktop_approval_secret_unavailable"
    FOCUS_CHANGED_ABORT = "desktop_focus_changed_abort"
    TCC_PERMISSION_DENIED = "desktop_tcc_permission_denied"
    SCREENSHOT_PREVIEW_REQUIRED = "desktop_screenshot_preview_required"
    ACTION_INVALID = "desktop_action_invalid"
    LEDGER_MISSING = "desktop_ledger_missing"


class ElementBounds(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    x: float
    y: float
    width: float = Field(ge=0.0)
    height: float = Field(ge=0.0)


class AccessibilityNode(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    element_id: str = Field(min_length=1, max_length=128)
    role: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=256)
    enabled: bool = True
    bounds: ElementBounds | None = None
    children: tuple[AccessibilityNode, ...] = ()


class AccessibilityTreeSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    app_id: str = Field(min_length=1, max_length=128)
    window_title: str = Field(default="", max_length=256)
    nodes: tuple[AccessibilityNode, ...] = ()


class DesktopGrantScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    app_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    allowed_actions: tuple[DesktopActionKind, ...] = Field(min_length=1, max_length=4)


class DesktopActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    app_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    action_kind: DesktopActionKind
    element_id: str = Field(min_length=1, max_length=128)
    text: str = Field(default="", max_length=4096)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    approval_token: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    approval_expires_at: int | None = Field(default=None, ge=1)
    destructive: bool = False
    screenshot_preview_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("element_id")
    @classmethod
    def no_control_chars(cls, value: str) -> str:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("element_id must not contain control characters")
        return value

    @model_validator(mode="after")
    def validate_text_for_action(self) -> DesktopActionRequest:
        if self.action_kind in (DesktopActionKind.CLICK, DesktopActionKind.FOCUS) and self.text:
            raise ValueError(f"text must be empty for {self.action_kind.value} actions")
        return self


class DesktopApprovalRequestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    app_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    action_kind: DesktopActionKind
    element_id: str = Field(min_length=1, max_length=128)
    text: str = Field(default="", max_length=4096)
    text_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    destructive: bool = False
    screenshot_preview_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    ttl_seconds: int = Field(default=120, ge=10, le=300)

    @field_validator("element_id")
    @classmethod
    def no_control_chars(cls, value: str) -> str:
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("element_id must not contain control characters")
        return value

    @model_validator(mode="after")
    def validate_payload(self) -> DesktopApprovalRequestPayload:
        if self.action_kind not in MUTATING_ACTIONS:
            raise ValueError("approval is only valid for mutating desktop actions")
        if self.action_kind in (DesktopActionKind.CLICK, DesktopActionKind.FOCUS) and self.text:
            raise ValueError(f"text must be empty for {self.action_kind.value} actions")
        return self


class DesktopApprovalMintRequest(DesktopApprovalRequestPayload):
    approval_id: str = Field(min_length=1, max_length=256)


class DesktopApprovalMintResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str
    approval_token: str = Field(pattern=r"^[0-9a-f]{64}$")
    approval_expires_at: int = Field(ge=1)
    app_id: str
    action_kind: DesktopActionKind
    element_id: str
    text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    idempotency_key: str
    destructive: bool = False
    screenshot_preview_sha256: str | None = None


class DesktopLedgerEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    idempotency_key: str
    owner_principal_id: str
    app_id: str
    action_kind: DesktopActionKind
    element_id: str
    text_sha256: str
    status: DesktopLedgerStatus
    reason: str = ""
    created_at: str
    updated_at: str


class DesktopControlStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool
    lane_state: InputLaneState
    active_holder: str | None = None
    adapter_available: bool
    driver_mode: DesktopDriverMode = DesktopDriverMode.UNCONFIGURED
    paired_node_id: str | None = None
    paired_node_platform: str | None = None
    grants: tuple[DesktopGrantScope, ...] = ()
    recent_ledger_count: int = 0
    in_doubt_count: int = 0

"""Governed desktop accessibility-tree reading and consented input lane (#1315)."""

from __future__ import annotations

from .models import (
    AccessibilityNode,
    AccessibilityTreeSnapshot,
    DesktopActionKind,
    DesktopActionRequest,
    DesktopControlErrorCode,
    DesktopControlStatus,
    DesktopGrantScope,
    DesktopLedgerEntry,
    DesktopLedgerStatus,
    InputLaneState,
)
from .service import (
    AccessibilityAdapter,
    DesktopControlError,
    DesktopControlService,
    FakeAccessibilityAdapter,
    UnconfiguredDesktopAdapter,
    compute_approval_token,
)

__all__ = [
    "AccessibilityAdapter",
    "AccessibilityNode",
    "AccessibilityTreeSnapshot",
    "DesktopActionKind",
    "DesktopActionRequest",
    "DesktopControlError",
    "DesktopControlErrorCode",
    "DesktopControlService",
    "DesktopControlStatus",
    "DesktopGrantScope",
    "DesktopLedgerEntry",
    "DesktopLedgerStatus",
    "FakeAccessibilityAdapter",
    "InputLaneState",
    "UnconfiguredDesktopAdapter",
    "compute_approval_token",
]

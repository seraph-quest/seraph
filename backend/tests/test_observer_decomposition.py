"""Focused unit tests verifying the Observer API decomposition (#1520)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.api import (
    observer,
    observer_artifacts,
    observer_continuity,
    observer_models,
    observer_presence,
)


def test_observer_router_preserves_all_public_routes_and_methods() -> None:
    actual = {
        (route.path, method)
        for route in observer.router.routes
        for method in getattr(route, "methods", set())
    }
    expected = {
        ("/observer/state", "GET"),
        ("/observer/context", "POST"),
        ("/observer/captures", "POST"),
        ("/observer/screen-artifacts", "GET"),
        ("/observer/screen-artifacts/{observation_id}/image", "GET"),
        ("/observer/screen-artifacts/{observation_id}/provider-output", "GET"),
        ("/observer/screen-artifacts/{observation_id}/codex-output", "GET"),
        ("/observer/screen-artifacts/{observation_id}/analysis", "GET"),
        ("/observer/screen-artifacts/{observation_id}/reanalyze", "POST"),
        ("/observer/screenshot-folder/scan", "POST"),
        ("/observer/daemon-status", "GET"),
        ("/observer/continuity", "GET"),
        ("/observer/notifications", "GET"),
        ("/observer/notifications/recovery", "GET"),
        ("/observer/notifications/next", "GET"),
        ("/observer/notifications/{notification_id}/ack", "POST"),
        ("/observer/notifications/{notification_id}/fail", "POST"),
        ("/observer/notifications/{notification_id}/display-attempted", "POST"),
        ("/observer/notifications/{notification_id}/reconcile", "POST"),
        ("/observer/notifications/{notification_id}/dismiss", "POST"),
        ("/observer/notifications/dismiss-all", "POST"),
        ("/observer/notifications/test", "POST"),
        ("/observer/interventions/{intervention_id}/feedback", "POST"),
        ("/observer/activity/today", "GET"),
        ("/observer/refresh", "POST"),
    }
    assert expected.issubset(actual)

    codex_routes = [
        route
        for route in observer.router.routes
        if getattr(route, "path", None) == "/observer/screen-artifacts/{observation_id}/codex-output"
    ]
    assert len(codex_routes) == 1
    assert getattr(codex_routes[0], "deprecated", False) is True


def test_observer_reexports_extracted_submodule_symbols() -> None:
    # Auth guards and cross-module imports (reports.py, nodes.py, middleware.py, activity.py, operator.py)
    assert observer._require_local_artifact_request is observer_artifacts._require_local_artifact_request
    assert observer._require_artifact_read_request is observer_artifacts._require_artifact_read_request
    assert observer._screen_artifact_root is observer_artifacts._screen_artifact_root
    assert callable(observer._require_authenticated_operator_binding)
    assert callable(observer.authenticate_paired_daemon_operator)
    assert callable(observer._read_bounded_body)

    # Continuity & presence helpers
    assert observer._continuity_surface is observer_continuity._continuity_surface
    assert observer._build_continuity_threads is observer_continuity._build_continuity_threads
    assert observer._build_continuity_recovery_actions is observer_continuity._build_continuity_recovery_actions
    assert observer._build_continuity_summary is observer_continuity._build_continuity_summary
    assert observer._observer_imported_reach_payload is observer_presence._observer_imported_reach_payload
    assert observer._observer_source_adapter_payload is observer_presence._observer_source_adapter_payload
    assert observer._presence_surface_boundary_pairing_fields is observer_presence._presence_surface_boundary_pairing_fields

    # Pydantic schema re-exports
    assert observer.ScreenContextRequest is observer_models.ScreenContextRequest
    assert observer.LocalCaptureUploadRequest is observer_models.LocalCaptureUploadRequest
    assert observer.DaemonStatusResponse is observer_models.DaemonStatusResponse
    assert observer.ObserverContinuityResponse is observer_models.ObserverContinuityResponse
    assert observer.NativeNotificationResponse is observer_models.NativeNotificationResponse

    # Process-state registry anchor stays on src.api.observer
    assert isinstance(observer._empty_poll_audited_at, dict)
    assert callable(observer._empty_poll_audit_due)


def test_observer_settings_monkeypatch_reaches_artifacts_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive_dir = tmp_path / "custom-archive"
    monkeypatch.delenv("SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR", raising=False)
    monkeypatch.setattr("src.api.observer.settings.workspace_dir", str(tmp_path / "workspace"))
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(archive_dir))

    assert observer._screen_artifact_root() == archive_dir.resolve()
    assert observer_artifacts._screen_artifact_root() == archive_dir.resolve()


@pytest.mark.asyncio
async def test_build_observer_continuity_snapshot_honors_facade_monkeypatches(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_reach = {"transport_statuses": [], "route_statuses": []}
    fake_imported = {
        "summary": {
            "family_count": 0,
            "active_family_count": 0,
            "attention_family_count": 0,
            "approval_family_count": 0,
        },
        "families": [],
    }
    fake_adapters = {
        "summary": {
            "adapter_count": 0,
            "ready_adapter_count": 0,
            "degraded_adapter_count": 0,
            "authenticated_adapter_count": 0,
            "authenticated_ready_adapter_count": 0,
            "authenticated_degraded_adapter_count": 0,
        },
        "adapters": [],
    }
    fake_presence = {
        "summary": {
            "surface_count": 0,
            "active_surface_count": 0,
            "ready_surface_count": 0,
            "attention_surface_count": 0,
            "paired_surface_count": 0,
            "unpaired_surface_count": 0,
            "revoked_surface_count": 0,
            "blocked_device_surface_count": 0,
        },
        "surfaces": [],
    }
    fake_daemon = {
        "connected": False,
        "daemon_alive": False,
        "last_post": None,
        "active_window": None,
        "has_screen_context": False,
        "capture_mode": "off",
        "pending_notification_count": 0,
    }

    monkeypatch.setattr(observer, "_observer_reach_payload", lambda: fake_reach)
    monkeypatch.setattr(observer, "_observer_imported_reach_payload", lambda: fake_imported)
    monkeypatch.setattr(observer, "_observer_source_adapter_payload", lambda: fake_adapters)
    monkeypatch.setattr(observer, "_observer_presence_surface_payload", lambda: fake_presence)
    monkeypatch.setattr(observer, "_daemon_status_payload", AsyncMock(return_value=fake_daemon))
    monkeypatch.setattr(observer.native_notification_queue, "list", AsyncMock(return_value=[]))
    monkeypatch.setattr(observer.session_manager, "list_sessions", AsyncMock(return_value=[]))

    from src.guardian.feedback import guardian_feedback_repository
    from src.observer.insight_queue import insight_queue

    monkeypatch.setattr(insight_queue, "peek_all", AsyncMock(return_value=[]))
    monkeypatch.setattr(guardian_feedback_repository, "list_recent", AsyncMock(return_value=[]))

    snapshot = await observer.build_observer_continuity_snapshot()
    assert snapshot["reach"] == fake_reach
    assert snapshot["imported_reach"] == fake_imported
    assert snapshot["source_adapters"] == fake_adapters
    assert snapshot["presence_surfaces"] == fake_presence
    assert snapshot["daemon"] == fake_daemon
    assert snapshot["summary"]["continuity_health"] == "ready"

"""Tests for governed end-of-day goal reports."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from datetime import date, datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

pytestmark = [pytest.mark.usefixtures("mocked_canonical_inference_context"), pytest.mark.usefixtures("db")]

from config.settings import settings
from src.audit.repository import audit_repository
from tests.support.http_clients import async_client_with_transport, no_caller_transport


def _llm_response(content: str) -> MagicMock:
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content=content))]
    return response


@pytest.fixture(autouse=True)
def allow_openrouter_screen_llm_for_existing_report_tests(monkeypatch):
    """Keep report mechanics tests independent from live OpenRouter credentials.

    The OpenRouter policy and proof contract has dedicated tests.  These tests
    exercise report aggregation and prompt construction, so they inject the
    already-admitted canonical route and still honor the feature-off setting.
    """
    from src.scheduler.screen_llm_policy import ScreenDerivedLlmDecision

    # The operator may disable reports in .env.dev. These mechanics tests opt
    # into their intercepted route; feature-off tests still override this.
    monkeypatch.setattr(settings, "end_of_day_report_llm_enabled", True)

    async def admitted_decision(runtime_path: str) -> ScreenDerivedLlmDecision:
        if not settings.end_of_day_report_llm_enabled:
            return ScreenDerivedLlmDecision(
                allowed=False,
                reason="llm_disabled",
                runtime_path=runtime_path,
                runtime_profile="",
            )
        return ScreenDerivedLlmDecision(
            allowed=True,
            reason="test_openrouter_profile_ready",
            runtime_path=runtime_path,
            runtime_profile="openrouter",
        )

    with patch(
        "src.scheduler.jobs.end_of_day_goal_report.screen_derived_llm_decision",
        side_effect=admitted_decision,
    ):
        yield


@pytest.mark.asyncio
async def test_build_report_uses_llm_over_screen_observations_and_goals(async_db):
    from src.db.models import Goal, ScreenObservation
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    async with async_db() as db:
        db.add(
            ScreenObservation(
                timestamp=datetime(2026, 6, 20, 10, 0, tzinfo=timezone.utc),
                app_name="Code",
                window_title="Seraph",
                activity_type="coding",
                project="seraph",
                summary="Implemented local Codex parsing with api_key=secret-value",
                duration_s=3600,
            )
        )
        db.add(
            Goal(
                id="goal1",
                path="/",
                level="daily",
                title="Improve Seraph local screen parsing",
                domain="productivity",
                status="active",
                sort_order=0,
            )
        )

    response = _llm_response("Useful LLM-authored report with token=hidden-value")

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=response),
    ) as completion:
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    assert report["summary"]["total_tracked_minutes"] == 60
    assert report["goal_alignment"] == []
    prompt = completion.await_args.kwargs["messages"][0]["content"]
    assert "Improve Seraph local screen parsing" in prompt
    assert "Critical Goal Comparison" not in prompt
    assert report["body"] == "Useful LLM-authored report with token=hidden-value"
    assert completion.await_args.kwargs["runtime_path"] == "end_of_day_goal_report"
    assert report["analysis_provider"].startswith("llm:")


@pytest.mark.asyncio
async def test_build_report_blocks_llm_when_disabled(async_db):
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.screen_llm_policy.settings.end_of_day_report_llm_enabled",
        False,
    ), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(),
    ) as completion:
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    completion.assert_not_awaited()
    assert report["analysis_provider"] == "blocked:llm_disabled"
    assert "blocked" in report["body"].lower()


@pytest.mark.asyncio
async def test_build_report_ignores_retired_local_routing_preferences(async_db):
    from src.db.models import ScreenObservation
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    async with async_db() as db:
        db.add(
            ScreenObservation(
                timestamp=datetime(2026, 6, 20, 10, 0, tzinfo=timezone.utc),
                app_name="Code",
                window_title="Private screen",
                activity_type="coding",
                project="seraph",
                summary="Screenshot-derived private summary",
                duration_s=60,
            )
        )

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.screen_llm_policy.settings.screen_derived_llm_allow_remote",
        False,
    ), patch(
        "src.scheduler.screen_llm_policy.settings.runtime_profile_preferences",
        "",
    ), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=_llm_response("OpenRouter report")),
    ) as completion:
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    completion.assert_awaited_once()
    assert report["body"] == "OpenRouter report"
    assert report["analysis_provider"].startswith("llm:openrouter:")


@pytest.mark.asyncio
async def test_build_report_blocks_generic_local_profile_even_with_safe_proof(async_db):
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report
    from src.scheduler.screen_llm_policy import ScreenDerivedLlmDecision

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.screen_llm_policy.settings.screen_derived_llm_allow_remote",
        False,
    ), patch(
        "src.scheduler.screen_llm_policy.settings.runtime_profile_preferences",
        "end_of_day_goal_report=local",
    ), patch(
        "src.scheduler.jobs.end_of_day_goal_report.screen_derived_llm_decision",
        new=AsyncMock(
            return_value=ScreenDerivedLlmDecision(
                allowed=False,
                reason="openrouter_cloud_policy_missing",
                runtime_path="end_of_day_goal_report",
                runtime_profile="openrouter",
            )
        ),
    ), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(),
    ) as completion:
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    completion.assert_not_awaited()
    assert report["analysis_provider"] == "blocked:openrouter_cloud_policy_missing"


@pytest.mark.asyncio
async def test_build_report_labels_governed_openrouter_profile(async_db):
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    response = _llm_response("Verified OpenRouter report")

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=response),
    ) as completion:
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    completion.assert_awaited_once()
    assert report["analysis_provider"].startswith("llm:openrouter:")


@pytest.mark.asyncio
async def test_build_report_uses_llm_by_default(async_db):
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    response = _llm_response("Default LLM report")
    completion = AsyncMock(return_value=response)

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=completion,
    ):
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    completion.assert_awaited_once()
    assert report["body"] == "Default LLM report"


@pytest.mark.asyncio
async def test_build_report_counts_screenshot_folder_observation_source(async_db):
    from src.db.models import ScreenObservation
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    details = [
        "capture_artifacts:"
        + json.dumps(
            {
                "provider": "screenshot_folder",
                "source": "local_image_directory",
                "image_path": "/tmp/screenshot-recorder/capture.png",
                "image_sha256": "abc123",
                "image_bytes": 67,
                "file_format": "png",
                "width": 1,
                "height": 1,
            },
            sort_keys=True,
        )
    ]
    async with async_db() as db:
        db.add(
            ScreenObservation(
                timestamp=datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc),
                app_name="Screenshot Folder",
                window_title="capture.png",
                activity_type="screen",
                project="seraph",
                summary="Screenshot image ingested from capture.png.",
                duration_s=None,
                details_json=json.dumps(details),
            )
        )

    response = _llm_response("Screenshot folder LLM report")
    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=response),
    ):
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    assert report["summary"]["total_observations"] == 1
    assert report["summary"]["by_source"] == {"screenshot_folder": 0}
    assert report["summary"]["source_observations"] == {"screenshot_folder": 1}
    assert report["summary"]["screenshot_samples"] == ["capture.png (png, 1x1, 67 B)"]
    assert report["body"] == "Screenshot folder LLM report"


@pytest.mark.asyncio
async def test_build_report_excludes_stale_screenshot_folder_observations_and_digests(async_db, monkeypatch):
    from src.db.models import MemoryEpisode, MemoryEpisodeType, ScreenObservation
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", "/tmp/screenshot-recorder")
    active_details = [
        "capture_artifacts:"
        + json.dumps(
            {
                "provider": "screenshot_folder",
                "image_path": "/tmp/screenshot-recorder/active.png",
                "image_sha256": "active",
            },
            sort_keys=True,
        ),
        "screenshot_analysis_status:"
        + json.dumps(
            {
                "status": "succeeded",
                "recorded_at": "2026-06-20T12:00:00+00:00",
            },
            sort_keys=True,
        ),
    ]
    stale_details = [
        "capture_artifacts:"
        + json.dumps(
            {
                "provider": "screenshot_folder",
                "image_path": "/tmp/screenshot-recorder/missing.png",
                "image_sha256": "missing",
            },
            sort_keys=True,
        ),
        "screenshot_analysis_status:"
        + json.dumps(
            {
                "status": "source_missing",
                "reason": "image file not found",
                "recorded_at": "2026-06-20T12:05:00+00:00",
            },
            sort_keys=True,
        ),
    ]
    old_root_details = [
        "capture_artifacts:"
        + json.dumps(
            {
                "provider": "screenshot_folder",
                "screenshot_folder": "/tmp/old-screenshot-recorder",
                "image_path": "/tmp/old-screenshot-recorder/old-root.png",
                "image_sha256": "old-root",
            },
            sort_keys=True,
        ),
        "screenshot_analysis_status:"
        + json.dumps(
            {
                "status": "pending",
                "reason": "queued_for_analysis",
                "recorded_at": "2026-06-20T12:10:00+00:00",
            },
            sort_keys=True,
        ),
    ]
    async with async_db() as db:
        db.add(
            ScreenObservation(
                id="active-screenshot-row",
                timestamp=datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc),
                app_name="Screenshot Folder",
                window_title="active.png",
                activity_type="screen",
                summary="Active screenshot summary.",
                details_json=json.dumps(active_details),
            )
        )
        db.add(
            ScreenObservation(
                id="stale-screenshot-row",
                timestamp=datetime(2026, 6, 20, 12, 5, tzinfo=timezone.utc),
                app_name="Screenshot Folder",
                window_title="missing.png",
                activity_type="screen",
                summary="Stale screenshot summary that should not count.",
                details_json=json.dumps(stale_details),
            )
        )
        db.add(
            ScreenObservation(
                id="old-root-screenshot-row",
                timestamp=datetime(2026, 6, 20, 12, 10, tzinfo=timezone.utc),
                app_name="Screenshot Folder",
                window_title="old-root.png",
                activity_type="screen",
                summary="Old root screenshot summary that should not count.",
                details_json=json.dumps(old_root_details),
            )
        )
        db.add(
            MemoryEpisode(
                episode_type=MemoryEpisodeType.observer,
                source_tool_name="screenshot_observation_digest",
                summary="Active screenshot digest",
                content="Active digest text survives.",
                metadata_json=json.dumps(
                    {
                        "artifact_schema": "seraph.screenshot_observation_digest.v1",
                        "window_start": "2026-06-20T12:00:00+00:00",
                        "window_end": "2026-06-20T12:15:00+00:00",
                        "observation_count": 1,
                        "observation_ids": ["active-screenshot-row"],
                    },
                    sort_keys=True,
                ),
                observed_at=datetime(2026, 6, 20, 12, 15, tzinfo=timezone.utc),
            )
        )
        db.add(
            MemoryEpisode(
                episode_type=MemoryEpisodeType.observer,
                source_tool_name="screenshot_observation_digest",
                summary="Stale screenshot digest",
                content="Stale digest text should not survive.",
                metadata_json=json.dumps(
                    {
                        "artifact_schema": "seraph.screenshot_observation_digest.v1",
                        "window_start": "2026-06-20T12:15:00+00:00",
                        "window_end": "2026-06-20T12:30:00+00:00",
                        "observation_count": 1,
                        "observation_ids": ["stale-screenshot-row"],
                    },
                    sort_keys=True,
                ),
                observed_at=datetime(2026, 6, 20, 12, 30, tzinfo=timezone.utc),
            )
        )
        db.add(
            MemoryEpisode(
                episode_type=MemoryEpisodeType.observer,
                source_tool_name="screenshot_observation_digest",
                summary="Old root screenshot digest",
                content="Old root digest text should not survive.",
                metadata_json=json.dumps(
                    {
                        "artifact_schema": "seraph.screenshot_observation_digest.v1",
                        "window_start": "2026-06-20T12:30:00+00:00",
                        "window_end": "2026-06-20T12:45:00+00:00",
                        "observation_count": 1,
                        "observation_ids": ["old-root-screenshot-row"],
                    },
                    sort_keys=True,
                ),
                observed_at=datetime(2026, 6, 20, 12, 45, tzinfo=timezone.utc),
            )
        )

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=_llm_response("Filtered screenshot report")),
    ) as completion:
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    assert report["summary"]["total_observations"] == 1
    assert report["summary"]["samples"] == ["Active screenshot summary."]
    assert report["screenshot_digests"]["count"] == 1
    assert report["screenshot_digests"]["digest_text"] == "Active digest text survives."
    prompt = completion.await_args.kwargs["messages"][0]["content"]
    assert "Active digest text survives." in prompt
    assert "Stale digest text should not survive." not in prompt
    assert "Old root digest text should not survive." not in prompt


@pytest.mark.asyncio
async def test_build_report_caps_screenshot_folder_duration_from_timestamp_gaps(async_db):
    from src.db.models import ScreenObservation
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    details = [
        "capture_artifacts:"
        + json.dumps(
            {
                "provider": "screenshot_folder",
                "image_path": "/tmp/screenshot-recorder/capture.png",
                "image_sha256": "abc123",
            },
            sort_keys=True,
        ),
        "screenshot_visual_run:"
        + json.dumps(
            {
                "schema_version": "seraph.screenshot_visual_dedupe.v1",
                "representative_path": "/tmp/screenshot-recorder/capture.png",
                "first_seen": datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc).isoformat(),
                "last_seen": datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc).isoformat(),
                "suppressed_count": 0,
            },
            sort_keys=True,
        ),
    ]
    async with async_db() as db:
        db.add(
            ScreenObservation(
                timestamp=datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc),
                app_name="Screenshot Folder",
                window_title="capture-1.png",
                activity_type="screen",
                duration_s=60 * 60 * 24,
                details_json=json.dumps(details),
            )
        )
        db.add(
            ScreenObservation(
                timestamp=datetime(2026, 6, 20, 12, 0, 10, tzinfo=timezone.utc),
                app_name="Screenshot Folder",
                window_title="capture-2.png",
                activity_type="screen",
                duration_s=60 * 60 * 24,
                details_json=json.dumps(details),
            )
        )
        db.add(
            ScreenObservation(
                timestamp=datetime(2026, 6, 20, 12, 30, tzinfo=timezone.utc),
                app_name="Screenshot Folder",
                window_title="capture-3.png",
                activity_type="screen",
                duration_s=60 * 60 * 24,
                details_json=json.dumps(details),
            )
        )

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=_llm_response("Duration LLM report")),
    ):
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    assert report["summary"]["total_tracked_minutes"] == 5
    assert report["summary"]["by_source"] == {"screenshot_folder": 310}
    assert report["body"] == "Duration LLM report"


@pytest.mark.asyncio
async def test_build_report_preserves_visual_run_duration(async_db):
    from src.db.models import ScreenObservation
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    observed_at = datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc)
    details = [
        "capture_artifacts:"
        + json.dumps(
            {
                "provider": "screenshot_folder",
                "image_path": "/tmp/screenshot-recorder/capture.png",
                "image_sha256": "abc123",
            },
            sort_keys=True,
        ),
        "screenshot_visual_run:"
        + json.dumps(
            {
                "schema_version": "seraph.screenshot_visual_dedupe.v1",
                "representative_path": "/tmp/screenshot-recorder/capture.png",
                "first_seen": observed_at.isoformat(),
                "last_seen": datetime(2026, 6, 20, 12, 7, tzinfo=timezone.utc).isoformat(),
                "suppressed_count": 41,
            },
            sort_keys=True,
        ),
    ]
    async with async_db() as db:
        db.add(
            ScreenObservation(
                timestamp=observed_at,
                app_name="Screenshot Folder",
                window_title="capture.png",
                activity_type="screen",
                duration_s=7 * 60,
                details_json=json.dumps(details),
            )
        )

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=_llm_response("Visual run report")),
    ):
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    assert report["summary"]["total_tracked_minutes"] == 7
    assert report["summary"]["by_source"] == {"screenshot_folder": 420}
    assert report["body"] == "Visual run report"


@pytest.mark.asyncio
async def test_build_report_passes_llm_digest_text_to_report_llm(async_db):
    from src.db.models import Goal, MemoryEpisode, MemoryEpisodeType
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    async with async_db() as db:
        db.add(
            Goal(
                id="goal-digest",
                path="/",
                level="daily",
                title="Ship Seraph screenshot digest report",
                domain="productivity",
                status="active",
                sort_order=0,
            )
        )
        db.add(
            MemoryEpisode(
                episode_type=MemoryEpisodeType.observer,
                source_tool_name="screenshot_observation_digest",
                summary="Screenshot digest window",
                content="\n".join(
                    [
                        "Screenshot digest 2026-06-20T10:00:00+00:00 to 2026-06-20T10:30:00+00:00",
                        "Observations: 2",
                        "LLM-authored notes:",
                        "- Seraph screenshot digest report implementation was visible.",
                        "- Billing migration is blocked by an unrelated provider.",
                    ]
                ),
                metadata_json=json.dumps(
                    {
                        "artifact_schema": "seraph.screenshot_observation_digest.v1",
                        "window_start": "2026-06-20T10:00:00+00:00",
                        "window_end": "2026-06-20T10:30:00+00:00",
                        "observation_count": 2,
                        "observation_ids": ["obs-a", "obs-b"],
                    },
                    sort_keys=True,
                ),
                observed_at=datetime(2026, 6, 20, 10, 30, tzinfo=timezone.utc),
            )
        )

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=_llm_response("Report judgment written by LLM")),
    ) as completion:
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    assert report["screenshot_digests"]["count"] == 1
    assert report["goal_alignment"] == []
    prompt = completion.await_args.kwargs["messages"][0]["content"]
    assert "Seraph screenshot digest report implementation was visible." in prompt
    assert report["body"] == "Report judgment written by LLM"


@pytest.mark.asyncio
async def test_build_report_leaves_goal_judgment_to_llm(async_db):
    from src.db.models import Goal, MemoryEpisode, MemoryEpisodeType
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    async with async_db() as db:
        db.add(
            Goal(
                id="goal-blocked",
                path="/",
                level="daily",
                title="Finish Seraph screenshot reports",
                domain="productivity",
                status="active",
                sort_order=0,
            )
        )
        db.add(
            MemoryEpisode(
                episode_type=MemoryEpisodeType.observer,
                source_tool_name="screenshot_observation_digest",
                summary="Screenshot digest window",
                content="\n".join(
                    [
                        "Screenshot digest 2026-06-20T11:00:00+00:00 to 2026-06-20T11:30:00+00:00",
                        "Observations: 1",
                        "LLM-authored notes:",
                        "- Seraph screenshot reports were being tested.",
                        "- Seraph screenshot reports are blocked by local VLM provider failure.",
                    ]
                ),
                metadata_json=json.dumps(
                    {
                        "artifact_schema": "seraph.screenshot_observation_digest.v1",
                        "window_start": "2026-06-20T11:00:00+00:00",
                        "window_end": "2026-06-20T11:30:00+00:00",
                        "observation_count": 1,
                        "observation_ids": ["obs-c"],
                    },
                    sort_keys=True,
                ),
                observed_at=datetime(2026, 6, 20, 11, 30, tzinfo=timezone.utc),
            )
        )

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=_llm_response("Blocked goal written by LLM")),
    ) as completion:
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    assert report["goal_alignment"] == []
    assert "local VLM provider failure" in completion.await_args.kwargs["messages"][0]["content"]
    assert report["body"] == "Blocked goal written by LLM"


@pytest.mark.asyncio
async def test_build_report_does_not_treat_named_external_provider_as_source(async_db):
    from src.db.models import ScreenObservation
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report

    details = [
        "capture_artifacts:"
        + json.dumps(
            {
                "provider": "external_recorder",
                "image_path": "/tmp/screenshots/capture.png",
                "image_bytes": 67,
                "file_format": "png",
            },
            sort_keys=True,
        )
    ]
    async with async_db() as db:
        db.add(
            ScreenObservation(
                timestamp=datetime(2026, 6, 20, 12, 0, tzinfo=timezone.utc),
                app_name="External Recorder",
                window_title="capture.png",
                activity_type="screen",
                summary="Producer-specific observation.",
                details_json=json.dumps(details),
            )
        )

    with patch.object(settings, "user_timezone", "UTC"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        new=AsyncMock(return_value=_llm_response("External provider LLM report")),
    ):
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    assert report["summary"]["source_observations"] == {"observer_daemon": 1}
    assert "external_recorder" not in report["summary"]["source_observations"]
    assert report["summary"]["screenshot_samples"] == []
    assert report["body"] == "External provider LLM report"


@pytest.mark.asyncio
async def test_run_report_stores_episode_and_keeps_email_preview_only(async_db):
    from src.db.models import MemoryEpisode
    from sqlmodel import select
    from src.scheduler.jobs.end_of_day_goal_report import run_end_of_day_goal_report

    with patch.object(
        settings, "email_reports_enabled", True
    ), patch.object(settings, "email_reports_preview_required", True), patch(
        "src.scheduler.jobs.end_of_day_goal_report.build_end_of_day_goal_report",
        new=AsyncMock(
            return_value={
                "date": "2026-06-20",
                "timezone": "UTC",
                "body": "Stored EOD report",
                "summary": {"total_observations": 2, "total_tracked_minutes": 45},
                "goal_alignment": [],
                "completed_goal_count": 0,
                "active_goal_count": 1,
            }
        ),
    ):
        await run_end_of_day_goal_report()

    async with async_db() as db:
        episodes = list((await db.execute(select(MemoryEpisode))).scalars().all())

    assert len(episodes) == 1
    assert episodes[0].source_tool_name == "end_of_day_goal_report"
    assert episodes[0].content == "Stored EOD report"

    events = await audit_repository.list_events(limit=10)
    assert any(
        event["event_type"] == "scheduler_job_succeeded"
        and event["tool_name"] == "end_of_day_goal_report"
        and event["details"]["email_status"] == "preview_required"
        for event in events
    )


@pytest.mark.asyncio
async def test_store_report_writes_durable_artifacts(async_db, tmp_path):
    from src.db.models import MemoryEpisode
    from sqlmodel import select
    from src.scheduler.jobs.end_of_day_goal_report import store_end_of_day_goal_report

    report = {
        "date": "2026-06-20",
        "timezone": "UTC",
        "body": "Stored durable EOD report",
        "summary": {"total_observations": 2, "total_tracked_minutes": 45},
        "goal_alignment": [{"goal_id": "g1", "status": "aligned"}],
        "completed_goal_count": 0,
        "active_goal_count": 1,
        "analysis_provider": "llm:test",
        "artifact_schema": "seraph.end_of_day_goal_report.v1",
    }

    with patch.object(settings, "report_archive_dir", str(tmp_path / "reports")):
        episode_id = await store_end_of_day_goal_report(report)

    async with async_db() as db:
        episode = (await db.execute(select(MemoryEpisode))).scalar_one()

    assert episode.id == episode_id
    metadata = json.loads(episode.metadata_json or "{}")
    artifacts = metadata["artifacts"]
    text_path = Path(artifacts["report_text_path"])
    json_path = Path(artifacts["report_json_path"])
    assert text_path.read_text(encoding="utf-8") == "Stored durable EOD report"
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["artifact_schema"] == "seraph.end_of_day_goal_report.v1"
    assert payload["report"]["analysis_provider"] == "llm:test"
    assert stat.S_IMODE(text_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(text_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(json_path.stat().st_mode) == 0o600
    assert artifacts["report_text_sha256"]
    assert artifacts["report_json_sha256"]


def test_archive_report_receipt_writes_private_metadata(tmp_path):
    from src.scheduler.jobs.end_of_day_goal_report import (
        EmailDeliveryResult,
        archive_end_of_day_report_receipt,
    )

    report = {
        "date": "2026-06-20",
        "analysis_provider": "llm:test",
        "artifacts": {"report_text_sha256": "abc123"},
    }

    with patch.object(settings, "report_archive_dir", str(tmp_path / "reports")):
        receipt = archive_end_of_day_report_receipt(
            action="manual-preview",
            report=report,
            episode_id="episode-1",
            email_result=EmailDeliveryResult(status="preview_only", reason="manual_preview"),
        )

    receipt_path = Path(receipt["receipt_path"])
    payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert payload["artifact_schema"] == "seraph.end_of_day_report_receipt.v1"
    assert payload["action"] == "manual-preview"
    assert payload["episode_id"] == "episode-1"
    assert payload["email"]["status"] == "preview_only"
    assert stat.S_IMODE(receipt_path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_email_delivery_requires_allowlisted_recipient_hash():
    from src.scheduler.jobs.end_of_day_goal_report import deliver_report_email

    with patch.object(settings, "email_reports_enabled", True), patch.object(
        settings, "email_reports_preview_required", False
    ), patch.object(settings, "email_reports_to", "user@example.com"), patch.object(
        settings, "email_reports_from", "seraph@example.com"
    ), patch.object(settings, "email_reports_to_allowlist", "other@example.com"), patch.object(
        settings, "smtp_host", "smtp.example.com"
    ):
        result = await deliver_report_email({"date": "2026-06-20", "body": "hello"})

    assert result.status == "blocked"
    assert result.reason == "recipient_not_allowlisted"
    assert result.recipient_hash is not None


@pytest.mark.asyncio
async def test_email_delivery_sends_only_when_configured_and_preview_disabled():
    from src.scheduler.jobs.end_of_day_goal_report import _recipient_hash, deliver_report_email

    smtp = MagicMock()
    smtp_context = MagicMock()
    smtp_context.__enter__.return_value = smtp

    with patch.object(settings, "email_reports_enabled", True), patch.object(
        settings, "email_reports_preview_required", False
    ), patch.object(settings, "email_reports_to", "user@example.com"), patch.object(
        settings, "email_reports_from", "seraph@example.com"
    ), patch.object(settings, "email_reports_to_allowlist", "user@example.com"), patch.object(
        settings, "smtp_host", "smtp.example.com"
    ), patch.object(settings, "smtp_port", 587), patch.object(
        settings, "smtp_use_tls", True
    ), patch.object(settings, "smtp_username", "user"), patch.object(
        settings, "smtp_password", "pass"
    ), patch("src.scheduler.jobs.end_of_day_goal_report.smtplib.SMTP", return_value=smtp_context):
        result = await deliver_report_email(
            {
                "date": "2026-06-20",
                "timezone": "UTC",
                "body": "hello",
                "summary": {
                    "total_tracked_minutes": 42,
                    "switch_count": 7,
                    "total_observations": 12,
                },
                "screenshot_digests": {"count": 2},
                "goal_alignment": [{"status": "aligned", "needle_movement": "pushed"}],
                "analysis_provider": "llm:test",
            }
        )

    assert result.status == "sent"
    assert result.recipient_hash == _recipient_hash("user@example.com")
    smtp.starttls.assert_called_once()
    smtp.login.assert_called_once_with("user", "pass")
    smtp.send_message.assert_called_once()
    sent_message = smtp.send_message.call_args.args[0]
    assert sent_message.get_body(preferencelist=("plain",)).get_content().strip() == "hello"
    html_body = sent_message.get_body(preferencelist=("html",)).get_content()
    assert "End-of-day report" in html_body
    assert "42m" in html_body
    assert "Raw screenshots are not attached" in html_body


@pytest.mark.asyncio
async def test_email_delivery_uses_resend_template_when_configured():
    from src.scheduler.jobs.end_of_day_goal_report import _recipient_hash, deliver_report_email

    captured_payload: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured_payload.update(json.loads(request.content.decode("utf-8")))
        assert request.headers["authorization"] == "Bearer re_test"
        return httpx.Response(200, json={"id": "email_123"})

    async_client_cls = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    with patch.object(settings, "email_reports_enabled", True), patch.object(
        settings, "email_reports_preview_required", False
    ), patch.object(settings, "email_reports_to", "user@example.com"), patch.object(
        settings, "email_reports_from", "Seraph <reports@example.com>"
    ), patch.object(settings, "email_reports_to_allowlist", "user@example.com"), patch.object(
        settings, "resend_api_key", "re_test"
    ), patch.object(settings, "resend_template_id", "tpl_seraph_daily"), patch.object(
        settings, "resend_api_url", "https://api.resend.test/emails"
    ), patch(
        "src.scheduler.jobs.end_of_day_goal_report.httpx.AsyncClient",
        async_client_with_transport(lambda: transport, base=async_client_cls, replace=True,
                                    check=no_caller_transport),
    ):
        result = await deliver_report_email(
            {
                "date": "2026-06-20",
                "timezone": "UTC",
                "body": "hello from template",
                "summary": {
                    "total_tracked_minutes": 42,
                    "switch_count": 7,
                    "total_observations": 12,
                },
                "screenshot_digests": {"count": 2},
                "goal_alignment": [{"status": "aligned", "needle_movement": "pushed"}],
                "analysis_provider": "llm:test",
            }
        )

    assert result.status == "sent"
    assert result.recipient_hash == _recipient_hash("user@example.com")
    assert result.provider_receipt == "email_123"
    assert captured_payload["template"] == {
        "id": "tpl_seraph_daily",
        "variables": {
            "REPORT_DATE": "2026-06-20",
            "TIMEZONE": "UTC",
            "ANALYSIS_PROVIDER": "llm:test",
            "TOTAL_TRACKED_MINUTES": 42,
            "CONTEXT_SWITCHES": 7,
            "SCREEN_OBSERVATIONS": 12,
            "SCREENSHOT_DIGESTS": 2,
            "REPORT_BODY": "hello from template",
        },
    }
    assert "html" not in captured_payload
    assert "text" not in captured_payload


@pytest.mark.asyncio
async def test_email_delivery_resend_template_missing_key_logs_skipped():
    from src.scheduler.jobs.end_of_day_goal_report import _recipient_hash, deliver_report_email

    with patch.object(settings, "email_reports_enabled", True), patch.object(
        settings, "email_reports_preview_required", False
    ), patch.object(settings, "email_reports_to", "user@example.com"), patch.object(
        settings, "email_reports_from", "Seraph <reports@example.com>"
    ), patch.object(settings, "email_reports_to_allowlist", "user@example.com"), patch.object(
        settings, "resend_api_key", ""
    ), patch.object(settings, "resend_template_id", "tpl_seraph_daily"), patch(
        "src.scheduler.jobs.end_of_day_goal_report.log_integration_event",
        new=AsyncMock(),
    ) as log_event:
        result = await deliver_report_email(
            {
                "date": "2026-06-20",
                "timezone": "UTC",
                "body": "hello from template",
                "summary": {
                    "total_tracked_minutes": 42,
                    "switch_count": 7,
                    "total_observations": 12,
                },
                "screenshot_digests": {"count": 2},
                "goal_alignment": [{"status": "aligned", "needle_movement": "pushed"}],
                "analysis_provider": "llm:test",
            }
        )

    assert result.status == "skipped"
    assert result.reason == "resend_api_key_missing"
    assert result.recipient_hash == _recipient_hash("user@example.com")
    log_event.assert_awaited_once_with(
        integration_type="email_report",
        name="resend_template",
        outcome="skipped",
        details={
            "reason": "resend_api_key_missing",
            "recipient_hash": _recipient_hash("user@example.com"),
            "provider_receipt": None,
        },
    )


@pytest.mark.asyncio
async def test_manual_report_preview_stores_report_and_receipt(async_db, tmp_path):
    from src.scheduler.jobs.end_of_day_goal_report import run_manual_end_of_day_goal_report

    with patch.object(settings, "report_archive_dir", str(tmp_path / "reports")), patch(
        "src.scheduler.jobs.end_of_day_goal_report.build_end_of_day_goal_report",
        new=AsyncMock(
            return_value={
                "date": "2026-06-20",
                "timezone": "UTC",
                "body": "Manual preview body",
                "summary": {"total_observations": 1, "total_tracked_minutes": 5},
                "goal_alignment": [],
                "completed_goal_count": 0,
                "active_goal_count": 1,
                "analysis_provider": "llm:test",
                "artifact_schema": "seraph.end_of_day_goal_report.v1",
            }
        ),
    ):
        result = await run_manual_end_of_day_goal_report(send_email=False)

    assert result["action"] == "manual-preview"
    assert result["email"]["status"] == "preview_only"
    assert result["report"]["body"] == "Manual preview body"
    assert result["report"]["artifacts"]["report_text_sha256"]
    assert result["report"]["artifacts"]["report_json_sha256"]
    assert result["report"]["artifacts"]["raw_artifact_path_exposed"] is False
    assert "report_text_path" not in result["report"]["artifacts"]
    assert "report_json_path" not in result["report"]["artifacts"]
    assert result["receipt"]["receipt_id"]
    assert result["receipt"]["receipt_sha256"]
    assert result["receipt"]["raw_receipt_path_exposed"] is False
    assert "receipt_path" not in result["receipt"]


@pytest.mark.asyncio
async def test_manual_report_send_respects_preview_required(async_db, tmp_path):
    from src.scheduler.jobs.end_of_day_goal_report import run_manual_end_of_day_goal_report

    with patch.object(settings, "report_archive_dir", str(tmp_path / "reports")), patch.object(
        settings, "email_reports_enabled", True
    ), patch.object(settings, "email_reports_preview_required", True), patch(
        "src.scheduler.jobs.end_of_day_goal_report.build_end_of_day_goal_report",
        new=AsyncMock(
            return_value={
                "date": "2026-06-20",
                "timezone": "UTC",
                "body": "Manual send body",
                "summary": {"total_observations": 1, "total_tracked_minutes": 5},
                "goal_alignment": [],
                "completed_goal_count": 0,
                "active_goal_count": 1,
                "analysis_provider": "llm:test",
                "artifact_schema": "seraph.end_of_day_goal_report.v1",
            }
        ),
    ):
        result = await run_manual_end_of_day_goal_report(send_email=True, preview_acknowledged=False)

    assert result["action"] == "manual-send"
    assert result["email"]["status"] == "preview_required"
    assert result["email"]["reason"] == "operator_preview_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["scheduled", "manual-send"])
async def test_a_guardian_blocked_report_records_blocked_and_sends_no_email(async_db, tmp_path, trigger):
    """#1140: the blocked report is stored (shown as blocked), never emailed, and its receipt says blocked."""
    from src.db.models import MemoryEpisode
    from sqlmodel import select
    from src.runtime_plugins.guardian_turns import GuardianBlocked
    from src.scheduler.jobs import end_of_day_goal_report as job

    deliver = AsyncMock()
    blocked = AsyncMock()
    with patch.object(settings, "report_archive_dir", str(tmp_path / "reports")), patch.object(
        settings, "email_reports_enabled", True
    ), patch.object(
        settings, "email_reports_preview_required", False
    ), patch.object(settings, "user_timezone", "UTC"), patch.object(
        job, "_collect_github_activity", AsyncMock(return_value=None)
    ), patch.object(
        job, "_report_completion", AsyncMock(side_effect=GuardianBlocked("cordis_guardian_not_ready"))
    ), patch.object(job, "report_guardian_blocked", blocked), patch.object(job, "deliver_report_email", deliver):
        if trigger == "scheduled":
            await job.run_end_of_day_goal_report()
        else:
            result = await job.run_manual_end_of_day_goal_report(send_email=True, preview_acknowledged=True)

    deliver.assert_not_awaited()
    blocked.assert_awaited_once()
    # The job writes its own receipt, so the shared helper adds no second Activity entry.
    assert blocked.await_args.kwargs["log_activity"] is False
    async with async_db() as db:
        (episode,) = list((await db.execute(select(MemoryEpisode))).scalars().all())
    assert json.loads(episode.metadata_json)["analysis_provider"] == "blocked:cordis_guardian_not_ready"
    receipts = list((tmp_path / "reports" / "receipts").rglob("*.json"))
    assert [json.loads(path.read_text())["status"] for path in receipts] == ["blocked"]
    events = [event for event in await audit_repository.list_events(limit=20)
              if event["tool_name"] == "end_of_day_goal_report"]
    assert not any(event["event_type"] == "scheduler_job_succeeded" for event in events)
    if trigger == "scheduled":
        (event,) = [event for event in events if event["event_type"] == "scheduler_job_blocked"]
        assert event["details"]["reason"] == "cordis_guardian_not_ready"
        assert event["details"]["email_status"] == "blocked"
    else:
        assert result["status"] == "blocked"
        assert result["email"] == {"status": "blocked", "reason": "guardian_blocked", "recipient_hash": None}
        assert result["receipt"]["status"] == "blocked"


@pytest.mark.asyncio
async def test_build_end_of_day_goal_report_populates_structured_goal_alignment_and_own_server_label(async_db):
    from src.db.models import Goal, GoalDomain, GoalLevel, GoalStatus
    from src.integrations.github_activity import REPORT_FIXED_SENTENCES
    from src.scheduler.jobs.end_of_day_goal_report import _report_llm_label, build_end_of_day_goal_report

    async with async_db() as db:
        db.add(
            Goal(
                id="goal-align-1",
                title="Ship Seraph companion loop",
                level=GoalLevel.weekly,
                domain=GoalDomain.productivity,
                status=GoalStatus.active,
            )
        )
        db.add(
            Goal(
                id="goal-done-2",
                title="Fix screenshot queue",
                level=GoalLevel.daily,
                domain=GoalDomain.productivity,
                status=GoalStatus.completed,
                completed_at=datetime(2026, 6, 20, 14, 0, tzinfo=timezone.utc),
                updated_at=datetime(2026, 6, 20, 14, 0, tzinfo=timezone.utc),
            )
        )

    fake_github = {
        "status": "complete",
        "message": REPORT_FIXED_SENTENCES["complete"],
        "reason_code": None,
        "limitations": [],
        "run_id": "run-1",
        "collected_until": "2026-06-20T23:00:00+00:00",
        "identity_login": "pawel",
        "model_context_allowed": True,
        "counts": {"commit": 1},
        "repositories": ["seraph-quest/seraph"],
        "items": [
            {
                "ref": "G1",
                "repository": "seraph-quest/seraph",
                "kind": "commit",
                "number": None,
                "short_sha": "abc1234",
                "title": "Fix core companion loop",
                "url": "https://github.com/seraph-quest/seraph/commit/abc1234",
                "occurred_at": "2026-06-20T15:00:00+00:00",
                "same_title_count": 1,
            }
        ],
        "items_total": 1,
    }
    llm_body = (
        "## Goals vs day\nShipped the core loop [G1].\n\n"
        "<goal_evidence>\n"
        "A1: G1, SCREEN\n"
        "</goal_evidence>"
    )
    fake_profile = MagicMock(model="qwen4-35b-a3b")

    with (
        patch.object(settings, "user_timezone", "UTC"),
        patch("src.integrations.github_activity.github_activity_for_report", new=AsyncMock(return_value=fake_github)),
        patch("src.scheduler.jobs.end_of_day_goal_report.provider_profiles", return_value={"own_server.text": fake_profile}),
        patch(
            "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
            new=AsyncMock(return_value=_llm_response(llm_body)),
        ),
    ):
        assert _report_llm_label("own_server.text") == "own_server.text:qwen4-35b-a3b"
        report = await build_end_of_day_goal_report(date(2026, 6, 20))

    alignment = {row["goal_id"]: row for row in report["goal_alignment"]}
    assert alignment["goal-align-1"]["status"] == "aligned"
    assert alignment["goal-align-1"]["github_refs"] == ["G1"]
    assert alignment["goal-align-1"]["screen_evidence"] is True
    assert alignment["goal-done-2"]["status"] == "completed"
    assert alignment["goal-done-2"]["completed"] is True

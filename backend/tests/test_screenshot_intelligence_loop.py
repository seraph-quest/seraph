"""Full-loop tests for screenshot-folder intelligence and reports."""

from __future__ import annotations

import os
import hashlib
import json
from datetime import date, datetime, timezone

import pytest
from unittest.mock import AsyncMock, MagicMock

from config.settings import settings
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.model_fabric.configuration import WorkloadPolicy
from src.security.trust_contract import AuthorityGrant, EgressClass, PrincipalType, TrustPrincipal
from src.utils.clock import FakeClock, set_clock
from tests.support.clock import install_clock


@pytest.mark.asyncio
async def test_screenshot_folder_analysis_digest_report_and_status_loop(
    async_db,
    client,
    tmp_path,
    monkeypatch,
):
    from src.db.models import Goal, MemoryEpisode, ScreenObservation
    from src.observer.screenshot_analysis_contract import parse_screenshot_analysis_output
    from src.observer.screenshot_folder_source import (
        analyze_pending_screenshot_folder_observations,
        scan_screenshot_folder,
    )
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report
    from src.scheduler.jobs.screenshot_observation_digest import build_screenshot_observation_digest
    from sqlmodel import select

    screenshot_root = tmp_path / "screenshots"
    screenshot_root.mkdir()
    image_bytes = b"fake png bytes"
    image_sha256 = hashlib.sha256(image_bytes).hexdigest()
    image = screenshot_root / "seraph-loop.png"
    duplicate_image = screenshot_root / "seraph-loop-copy.png"
    image.write_bytes(image_bytes)
    duplicate_image.write_bytes(image_bytes)
    captured_at = datetime(2026, 6, 30, 10, 5, tzinfo=timezone.utc)
    os.utime(image, (captured_at.timestamp(), captured_at.timestamp()))
    os.utime(duplicate_image, (captured_at.timestamp(), captured_at.timestamp()))
    analysis = parse_screenshot_analysis_output(
        {
            "schema_version": "seraph.screenshot_analysis.v1",
            "prompt_version": "seraph.screenshot_analysis.prompt.v1",
            "summary": "The user is implementing Seraph screenshot intelligence loop tests.",
            "detailed_observations": [
                "A test covers screenshot ingestion, digest creation, and reporting."
            ],
            "activity_type": "coding",
            "project": "seraph",
            "applications": ["editor"],
            "visible_artifacts": ["test_screenshot_intelligence_loop.py"],
            "key_visible_text": ["screenshot intelligence loop"],
            "user_intent": "Verify the complete Seraph screenshot analysis path.",
            "goal_alignment": {
                "status": "aligned",
                "goal_refs": ["Seraph screenshot intelligence loop"],
                "evidence": ["The visible work is the screenshot loop test."],
                "needle_movement": "pushed",
            },
            "confidence": 0.9,
            "sensitive_content_seen": False,
            "privacy_notes": [],
            "report_tags": ["screenshots", "daily-report"],
        }
    )

    analyzer_calls = []

    async def fake_analyze_screenshot_image(_image_path, _artifacts):
        analyzer_calls.append((_image_path, dict(_artifacts)))
        return analysis

    digest_response = MagicMock()
    digest_response.choices = [
        MagicMock(
            message=MagicMock(
                content=(
                    "LLM digest: the user worked on the Seraph screenshot intelligence loop "
                    "and made report-pipeline progress."
                )
            )
        )
    ]
    report_response = MagicMock()
    report_response.choices = [
        MagicMock(
            message=MagicMock(
                content=(
                    "LLM report: the day pushed the Seraph screenshot intelligence loop forward. "
                    "Goals vs day: aligned and moving, with no Python-authored semantic summary."
                )
            )
        )
    ]
    completion = AsyncMock(side_effect=[digest_response, report_response])

    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.analyze_screenshot_image",
        fake_analyze_screenshot_image,
    )
    monkeypatch.setattr(
        "src.scheduler.jobs.screenshot_observation_digest.completion_with_fallback",
        completion,
    )
    monkeypatch.setattr(
        "src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback",
        completion,
    )
    from src.scheduler.screen_llm_policy import ScreenDerivedLlmDecision

    async def admitted_screen_llm_decision(runtime_path: str) -> ScreenDerivedLlmDecision:
        return ScreenDerivedLlmDecision(
            allowed=True,
            reason="test_near_tee_profile_ready",
            runtime_path=runtime_path,
            runtime_profile="near_tee.text",
        )

    def near_tee_route_policy(runtime_path: str) -> WorkloadPolicy:
        # OpenRouter is retired (#1484): the digest and report summaries run on
        # the live NEAR TEE text route, so the canonical context binds to it.
        return WorkloadPolicy(
            runtime_path,
            egress_class=EgressClass.CLOUD_ALLOWED_FULL,
            cloud_egress_acknowledged=True,
            allowed_provider_kinds=("near_tee",),
            allowed_profile_ids=("near_tee.text",),
        )

    # The loop uses a deterministic analyzer stub and a stubbed completion.
    # Admit the governed NEAR TEE route explicitly so the test does not depend
    # on a NEAR credential or a persisted proof bundle.
    monkeypatch.setattr(
        "src.model_fabric.caller_context.effective_workload_policy",
        near_tee_route_policy,
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "src.scheduler.jobs.screenshot_observation_digest.screen_derived_llm_decision",
        admitted_screen_llm_decision,
    )
    monkeypatch.setattr(
        "src.scheduler.jobs.end_of_day_goal_report.screen_derived_llm_decision",
        admitted_screen_llm_decision,
    )
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))
    monkeypatch.setattr("src.api.settings.settings.screen_analysis_provider", "near_tee")
    monkeypatch.setattr("src.observer.screen_analysis_settings.settings.workspace_dir", str(tmp_path / "workspace"))
    resp = await client.put("/api/settings/screen-analysis", json={"delete_after_analysis": False})
    assert resp.status_code == 200 and resp.json()["delete_after_analysis"] is False
    async with async_db() as db:
        db.add(
            Goal(
                id="goal-loop",
                path="/",
                level="daily",
                title="Ship Seraph screenshot intelligence loop",
                domain="productivity",
                status="active",
                sort_order=0,
            )
        )

    scan_result = await scan_screenshot_folder(screenshot_root, limit=10)
    duplicate_scan_result = await scan_screenshot_folder(screenshot_root, limit=10)
    analysis_result = await analyze_pending_screenshot_folder_observations(limit=10)
    tokens = set_runtime_context(
        "screenshot-intelligence-loop",
        "high_risk",
        trust_principal=TrustPrincipal(
            principal_id="service:screenshot-intelligence-test",
            principal_type=PrincipalType.SERVICE,
            grants=(AuthorityGrant.MODEL_INFERENCE,),
            session_id="screenshot-intelligence-loop",
        ),
    )
    try:
        digest_result = await build_screenshot_observation_digest(
            window_start=datetime(2026, 6, 30, 10, 0, tzinfo=timezone.utc),
            window_end=datetime(2026, 6, 30, 10, 30, tzinfo=timezone.utc),
        )
        with monkeypatch.context() as report_patch:
            report_patch.setattr(settings, "user_timezone", "UTC")
            report = await build_end_of_day_goal_report(date(2026, 6, 30))
    finally:
        reset_runtime_context(tokens)

    # This loop asserts the summaries' contents, so they must finish. The
    # endpoint bounds each summary with ``get_clock().wait_for`` (#670); on the
    # fake clock a bound fires only when a test advances it, so the production
    # budgets stay unchanged and the summaries finish however slow the runner
    # is (#1408, the pattern from test_settings_api.py).
    previous_clock = install_clock(FakeClock())
    try:
        status = (await client.get("/api/settings/artifact-storage")).json()
    finally:
        set_clock(previous_clock)
    async with async_db() as db:
        observations = list((await db.execute(select(ScreenObservation))).scalars().all())
        episodes = list((await db.execute(select(MemoryEpisode))).scalars().all())

    assert scan_result.ingested == 1
    assert scan_result.skipped_duplicates == 1
    assert duplicate_scan_result.ingested == 0
    assert duplicate_scan_result.skipped_duplicates == 2
    assert analysis_result.scanned == 1
    assert analysis_result.analyzed == 1
    assert analysis_result.failed == 0
    assert len(analyzer_calls) == 1
    analyzed_path, analyzed_artifacts = analyzer_calls[0]
    assert analyzed_path in {image.resolve(), duplicate_image.resolve()}
    assert analyzed_artifacts["provider"] == "screenshot_folder"
    assert analyzed_artifacts["source"] == "local_image_directory"
    assert analyzed_artifacts["created_at"] == captured_at.isoformat()
    assert analyzed_artifacts["image_sha256"] == image_sha256
    assert "manifest" not in analyzed_artifacts
    assert "service" not in analyzed_artifacts
    assert len(observations) == 1
    assert observations[0].timestamp.replace(tzinfo=timezone.utc) == captured_at
    details = json.loads(observations[0].details_json or "[]")
    assert f"screenshot_folder_image_sha256:{image_sha256}" in details
    assert any(str(item).startswith("capture_artifacts:") for item in details)
    assert any(str(item).startswith("screenshot_analysis:") for item in details)
    assert any(str(item).startswith("screenshot_analysis_status:") for item in details)
    assert digest_result.status == "created"
    assert digest_result.observation_count == 1
    digest_episode = next(
        episode for episode in episodes if episode.source_tool_name == "screenshot_observation_digest"
    )
    digest_metadata = json.loads(digest_episode.metadata_json or "{}")
    assert digest_metadata["observation_ids"] == [observations[0].id]
    assert digest_metadata["observation_count"] == 1
    assert digest_episode.content == (
        "LLM digest: the user worked on the Seraph screenshot intelligence loop "
        "and made report-pipeline progress."
    )
    assert str(image.resolve()) not in digest_episode.content
    assert image_sha256 not in digest_episode.content
    assert report["screenshot_digests"]["count"] == 1
    assert report["screenshot_digests"]["observation_ids"] == [observations[0].id]
    assert report["screenshot_digests"]["digest_text"] == digest_episode.content
    assert report["goal_alignment"] == []
    assert report["body"] == (
        "LLM report: the day pushed the Seraph screenshot intelligence loop forward. "
        "Goals vs day: aligned and moving, with no Python-authored semantic summary."
    )
    assert completion.await_count == 2
    assert completion.await_args_list[0].kwargs["runtime_path"] == "screenshot_observation_digest"
    assert completion.await_args_list[1].kwargs["runtime_path"] == "end_of_day_goal_report"
    for call in completion.await_args_list:
        assert call.kwargs["request_context"].allowed_provider_kinds == ("near_tee",)
    report_prompt = completion.await_args_list[1].kwargs["messages"][0]["content"]
    assert digest_episode.content in report_prompt
    assert "screenshot intelligence loop" in report_prompt
    assert status["screenshot_folder"]["analysis"]["observation_count"] == 1
    assert status["screenshot_folder"]["analysis"]["analysis_status"]["succeeded"] == 1
    assert status["screenshot_folder"]["analysis"]["analysis_failures"] == 0
    assert status["screenshot_folder"]["analysis"]["analysis_backlog"] == 0
    assert status["screenshot_folder"]["analysis"]["digest_count"] == 1
    assert image.exists() and duplicate_image.exists()


@pytest.mark.asyncio
async def test_screenshot_folder_default_deletes_images_after_analysis_and_preserves_report(
    async_db,
    client,
    tmp_path,
    monkeypatch,
):
    from sqlmodel import select

    from src.db.models import MemoryEpisode, ScreenObservation
    from src.observer.screenshot_analysis_contract import parse_screenshot_analysis_output
    from src.observer.screenshot_folder_source import (
        analyze_pending_screenshot_folder_observations,
        scan_screenshot_folder,
    )
    from src.scheduler.jobs.end_of_day_goal_report import build_end_of_day_goal_report
    from src.scheduler.jobs.screenshot_observation_digest import build_screenshot_observation_digest
    from src.scheduler.screen_llm_policy import ScreenDerivedLlmDecision

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    screenshot_root = tmp_path / "screenshots"
    screenshot_root.mkdir()
    image_bytes = b"fake png bytes for deletion loop"
    image = screenshot_root / "seraph-delete.png"
    duplicate = screenshot_root / "seraph-delete-dup.png"
    image.write_bytes(image_bytes)
    duplicate.write_bytes(image_bytes)
    captured_at = datetime(2026, 6, 30, 10, 5, tzinfo=timezone.utc)
    os.utime(image, (captured_at.timestamp(), captured_at.timestamp()))
    os.utime(duplicate, (captured_at.timestamp(), captured_at.timestamp()))

    analysis = parse_screenshot_analysis_output(
        {
            "schema_version": "seraph.screenshot_analysis.v1",
            "prompt_version": "seraph.screenshot_analysis.prompt.v1",
            "summary": "Analyzed screenshot before safe cleanup.",
            "activity_type": "coding",
            "project": "seraph",
            "confidence": 0.9,
        }
    )

    async def fake_analyze(_image_path, _artifacts):
        return analysis

    digest_response = MagicMock(
        choices=[MagicMock(message=MagicMock(content="LLM digest from deleted-after-analysis screenshot."))]
    )
    report_response = MagicMock(
        choices=[MagicMock(message=MagicMock(content="LLM report preserving analyzed screenshot evidence."))]
    )
    completion = AsyncMock(side_effect=[digest_response, report_response])

    async def admitted_screen_llm_decision(runtime_path: str) -> ScreenDerivedLlmDecision:
        return ScreenDerivedLlmDecision(
            allowed=True,
            reason="test_own_server_ready",
            runtime_path=runtime_path,
            runtime_profile="own_server.text",
        )

    def own_server_route_policy(runtime_path: str) -> WorkloadPolicy:
        return WorkloadPolicy(
            runtime_path,
            egress_class=EgressClass.LOCAL_ONLY,
            cloud_egress_acknowledged=False,
            allowed_provider_kinds=("own_server",),
            allowed_profile_ids=("own_server.text",),
        )

    monkeypatch.setattr("src.observer.screen_analysis_settings.settings.workspace_dir", str(workspace))
    monkeypatch.setattr("src.api.settings.settings.workspace_dir", str(workspace))
    monkeypatch.setattr("src.api.observer.settings.workspace_dir", str(workspace))
    monkeypatch.setattr("src.observer.screenshot_folder_source.settings.workspace_dir", str(workspace))
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(screenshot_root))
    monkeypatch.setattr("src.observer.screenshot_folder_source.analyze_screenshot_image", fake_analyze)
    monkeypatch.setattr("src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled", lambda: True)
    monkeypatch.setattr("src.scheduler.jobs.screenshot_observation_digest.completion_with_fallback", completion)
    monkeypatch.setattr("src.scheduler.jobs.end_of_day_goal_report.completion_with_fallback", completion)
    monkeypatch.setattr("src.model_fabric.caller_context.effective_workload_policy", own_server_route_policy)
    monkeypatch.setattr(
        "src.scheduler.jobs.screenshot_observation_digest.screen_derived_llm_decision",
        admitted_screen_llm_decision,
    )
    monkeypatch.setattr(
        "src.scheduler.jobs.end_of_day_goal_report.screen_derived_llm_decision",
        admitted_screen_llm_decision,
    )

    scan_result = await scan_screenshot_folder(screenshot_root, limit=10)
    assert scan_result.ingested == 1
    assert scan_result.skipped_duplicates == 1
    assert image.exists() != duplicate.exists()

    analysis_result = await analyze_pending_screenshot_folder_observations(limit=10)
    assert analysis_result.analyzed == 1
    assert analysis_result.failed == 0
    assert not image.exists() and not duplicate.exists()

    tokens = set_runtime_context(
        "screenshot-delete-loop",
        "high_risk",
        trust_principal=TrustPrincipal(
            principal_id="service:screenshot-delete-test",
            principal_type=PrincipalType.SERVICE,
            grants=(AuthorityGrant.MODEL_INFERENCE,),
            session_id="screenshot-delete-loop",
        ),
    )
    try:
        digest_result = await build_screenshot_observation_digest(
            window_start=datetime(2026, 6, 30, 10, 0, tzinfo=timezone.utc),
            window_end=datetime(2026, 6, 30, 10, 30, tzinfo=timezone.utc),
        )
        with monkeypatch.context() as report_patch:
            report_patch.setattr(settings, "user_timezone", "UTC")
            report = await build_end_of_day_goal_report(date(2026, 6, 30))
    finally:
        reset_runtime_context(tokens)

    async with async_db() as db:
        obs = (await db.execute(select(ScreenObservation))).scalar_one()
        episodes = list((await db.execute(select(MemoryEpisode))).scalars().all())

    assert "screenshot_analysis:" in (obs.details_json or "")
    details = json.loads(obs.details_json or "[]")
    capture_artifacts = next(
        json.loads(item.removeprefix("capture_artifacts:"))
        for item in details
        if item.startswith("capture_artifacts:")
    )
    assert capture_artifacts["image_deleted"] is True
    assert bool(capture_artifacts.get("image_deleted_at"))
    assert digest_result.status == "created"
    assert report["screenshot_digests"]["count"] == 1
    assert any(ep.content == "LLM digest from deleted-after-analysis screenshot." for ep in episodes)

    analysis_resp = await client.get(f"/api/observer/screen-artifacts/{obs.id}/analysis")
    assert analysis_resp.status_code == 200
    assert analysis_resp.json()["image_available"] is False
    assert (await client.get(f"/api/observer/screen-artifacts/{obs.id}/image")).status_code == 404

    previous_clock = install_clock(FakeClock())
    try:
        storage = (await client.get("/api/settings/artifact-storage")).json()
    finally:
        set_clock(previous_clock)
    assert storage["screenshot_folder"]["delete_after_analysis"] is True
    assert storage["screenshot_folder"]["image_count"] == 0
    assert storage["screenshot_folder"]["analysis"]["analysis_status"]["succeeded"] == 1
    assert storage["screenshot_folder"]["analysis"]["source_missing_count"] == 0

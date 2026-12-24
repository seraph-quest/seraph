"""Tests for preserved screen capture artifact inspection endpoints."""

import asyncio
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from src.db.models import ScreenObservation
from src.observer.screenshot_analysis_contract import ScreenshotAnalysis


@pytest.mark.asyncio
async def test_screen_artifacts_are_persisted_listed_and_served(async_db, client, tmp_path, monkeypatch):
    monkeypatch.setattr("src.api.observer.settings.workspace_dir", str(tmp_path / "workspace"))
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(tmp_path))
    image_path = tmp_path / "capture.png"
    output_path = tmp_path / "capture.provider.txt"
    analysis_path = tmp_path / "capture.analysis.json"
    image_path.write_bytes(b"png bytes")
    output_path.write_text('{"summary":"Codex saw the editor"}', encoding="utf-8")
    analysis_path.write_text(
        json.dumps({"summary": "Codex saw the editor", "activity": "coding"}),
        encoding="utf-8",
    )

    artifacts = {
        "id": "artifact-1",
        "image_path": str(image_path),
        "provider_output_path": str(output_path),
        "analysis_path": str(analysis_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    resp = await client.post(
        "/api/observer/context",
        json={
            "active_window": "VS Code - seraph",
            "observation": {
                "app": "VS Code",
                "window_title": "seraph",
                "activity": "coding",
                "project": "seraph",
                "summary": "Codex saw the editor",
                "details": ["editing screen artifacts"],
                "capture_artifacts": artifacts,
            },
            "switch_timestamp": 1700000000.0,
        },
    )
    assert resp.status_code == 200

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    stored_details = json.loads(observation.details_json or "[]")
    assert "editing screen artifacts" in stored_details
    assert any(item.startswith("capture_artifacts:") for item in stored_details)

    list_resp = await client.get("/api/observer/screen-artifacts")
    assert list_resp.status_code == 200
    item = list_resp.json()["items"][0]
    assert item["observation_id"] == observation.id
    assert item["artifacts"]["image_url"].endswith(f"/{observation.id}/image")
    assert "codex_output_url" not in item["artifacts"]
    assert item["artifacts"]["provider_output_url"].endswith(f"/{observation.id}/provider-output")

    image_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/image")
    assert image_resp.status_code == 200
    assert image_resp.content == b"png bytes"
    assert image_resp.headers["content-type"] == "image/png"

    output_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/provider-output")
    assert output_resp.status_code == 200
    assert output_resp.text == '{"summary":"Codex saw the editor"}'

    legacy_output_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/codex-output")
    assert legacy_output_resp.status_code == 200
    assert legacy_output_resp.text == output_resp.text

    analysis_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/analysis")
    assert analysis_resp.status_code == 200
    assert analysis_resp.json()["summary"] == "Codex saw the editor"


@pytest.mark.asyncio
async def test_legacy_codex_output_path_remains_readable(async_db, client, tmp_path, monkeypatch):
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(tmp_path))
    output_path = tmp_path / "legacy.codex.txt"
    output_path.write_text("legacy provider output", encoding="utf-8")
    artifacts = {
        "id": "legacy-artifact",
        "image_path": str(tmp_path / "missing.png"),
        "codex_output_path": str(output_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    async with async_db() as db:
        observation = ScreenObservation(
            app_name="Legacy capture",
            summary="Legacy output metadata",
            details_json=json.dumps(["capture_artifacts:" + json.dumps(artifacts)]),
        )
        db.add(observation)

    response = await client.get(f"/api/observer/screen-artifacts/{observation.id}/provider-output")

    assert response.status_code == 200
    assert response.text == "legacy provider output"


@pytest.mark.asyncio
async def test_screen_artifact_endpoints_reject_paths_outside_archive(async_db, client, tmp_path, monkeypatch):
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(tmp_path))
    outside = tmp_path.parent / "outside.png"
    outside.write_bytes(b"not allowed")
    artifacts = {
        "id": "artifact-2",
        "image_path": str(outside),
        "codex_output_path": str(tmp_path / "missing.txt"),
        "analysis_path": str(tmp_path / "missing.json"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    async with async_db() as db:
        observation = ScreenObservation(
            app_name="VS Code",
            window_title="seraph",
            activity_type="coding",
            summary="Outside artifact path",
            details_json=json.dumps(["capture_artifacts:" + json.dumps(artifacts)]),
        )
        db.add(observation)

    resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/image")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_screen_artifact_endpoints_are_localhost_only(app, async_db, tmp_path, monkeypatch):
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(tmp_path))
    transport = ASGITransport(app=app, client=("192.0.2.10", 53210))
    async with AsyncClient(transport=transport, base_url="http://test") as remote_client:
        resp = await remote_client.get("/api/observer/screen-artifacts")

    assert resp.status_code == 403
    assert resp.json()["detail"] == "Screen artifacts are only available from localhost"


@pytest.mark.asyncio
async def test_screen_artifacts_ignore_named_external_provider(async_db, client, tmp_path, monkeypatch):
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(tmp_path))
    image_path = tmp_path / "capture.png"
    image_path.write_bytes(b"png bytes")
    artifacts = {
        "id": "external-recorder-artifact",
        "provider": "external_recorder",
        "screenshot_folder": str(tmp_path),
        "image_path": str(image_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    async with async_db() as db:
        observation = ScreenObservation(
            app_name="External Recorder",
            window_title="capture.png",
            activity_type="screen",
            summary="Producer-specific artifact",
            details_json=json.dumps(["capture_artifacts:" + json.dumps(artifacts)]),
        )
        db.add(observation)

    list_resp = await client.get("/api/observer/screen-artifacts")
    assert list_resp.status_code == 200
    assert list_resp.json()["items"] == []

    image_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/image")
    assert image_resp.status_code == 404


@pytest.mark.asyncio
async def test_screen_artifact_root_prefers_seraph_archive_env(tmp_path, monkeypatch):
    from src.api.observer import _screen_artifact_root

    preferred = tmp_path / "seraph-screen"
    fallback = tmp_path / "fallback-screen"
    monkeypatch.setattr("src.api.observer.settings.workspace_dir", str(tmp_path / "workspace"))
    monkeypatch.setenv("SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR", str(preferred))
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(fallback))

    assert _screen_artifact_root() == preferred.resolve()


@pytest.mark.asyncio
async def test_screen_artifact_root_prefers_screen_analysis_settings(tmp_path, monkeypatch):
    from src.api.observer import _screen_artifact_root

    workspace = tmp_path / "workspace"
    preferred = tmp_path / "settings-screen"
    env_fallback = tmp_path / "env-screen"
    workspace.mkdir()
    (workspace / "screen-analysis-settings.json").write_text(
        json.dumps({"archive_dir": str(preferred)}),
        encoding="utf-8",
    )
    monkeypatch.setattr("src.api.observer.settings.workspace_dir", str(workspace))
    monkeypatch.setenv("SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR", str(env_fallback))

    assert _screen_artifact_root() == preferred.resolve()


@pytest.mark.asyncio
async def test_screenshot_folder_scan_persists_observation_and_serves_image(
    async_db, client, tmp_path, monkeypatch
):
    root = tmp_path / "screenshots"
    image = _write_screenshot(root, name="capture-valid.png")
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled",
        lambda: False,
    )

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["screenshot_folder"] == str(root.resolve())
    assert "artifact_root" not in payload
    assert payload["scanned"] == 1
    assert payload["ingested"] == 1
    assert payload["rejected"] == []

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    assert observation.app_name == "Screenshot Folder"
    assert observation.summary == "Screenshot image added from folder: capture-valid.png (png, 9 B)."
    stored_details = json.loads(observation.details_json or "[]")
    image_sha256 = hashlib.sha256(image.read_bytes()).hexdigest()
    assert f"screenshot_folder_image_sha256:{image_sha256}" in stored_details
    artifact_details = [
        json.loads(item.removeprefix("capture_artifacts:"))
        for item in stored_details
        if isinstance(item, str) and item.startswith("capture_artifacts:")
    ][0]
    assert artifact_details["provider"] == "screenshot_folder"
    assert artifact_details["source"] == "local_image_directory"
    assert artifact_details["screenshot_folder"] == str(root.resolve())
    assert "artifact_root" not in artifact_details
    assert artifact_details["image_path"] == str(image.resolve())
    assert artifact_details["image_sha256"] == image_sha256
    assert artifact_details["file_format"] == "png"
    assert artifact_details["image_bytes"] == len(image.read_bytes())
    assert artifact_details["width"] is None
    assert artifact_details["height"] is None
    assert "analysis_path" not in artifact_details
    assert "provider_output_path" not in artifact_details

    list_resp = await client.get("/api/observer/screen-artifacts")
    assert list_resp.status_code == 200
    item = list_resp.json()["items"][0]
    assert item["artifacts"]["provider"] == "screenshot_folder"
    assert item["artifacts"]["image_url"].endswith(f"/{observation.id}/image")
    assert item["artifacts"]["analysis_url"].endswith(f"/{observation.id}/analysis")
    assert "codex_output_url" not in item["artifacts"]
    assert "provider_output_url" not in item["artifacts"]

    image_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/image")
    assert image_resp.status_code == 200
    assert image_resp.content == image.read_bytes()

    analysis_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/analysis")
    assert analysis_resp.status_code == 200
    analysis = analysis_resp.json()
    assert analysis["provider"] == "screenshot_folder"
    assert analysis["analysis"]["analysis_owner"] == "seraph"
    assert analysis["analysis"]["source"] == "local_screenshot_folder"
    assert analysis["analysis"]["semantic_status"] == "blocked"
    assert analysis["analysis"]["semantic_status_detail"]["status"] == "blocked"
    assert analysis["analysis"]["semantic_status_detail"]["reason"] == (
        "remote_inference_blocked:configuration_required"
    )
    assert analysis["analysis"]["image_sha256"] == image_sha256
    assert analysis["analysis"]["image_bytes"] == len(image.read_bytes())
    assert analysis["analysis"]["file_format"] == "png"
    assert analysis["analysis"]["report_ready"] is True
    assert analysis["image_sha256"] == image_sha256

    output_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/provider-output")
    assert output_resp.status_code == 200
    assert "screenshot folder source only provided the image file" in output_resp.text


@pytest.mark.asyncio
async def test_screenshot_folder_scan_uses_file_mtime_as_observation_timestamp(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    image = _write_screenshot(root, name="capture-time.png")
    captured_at = datetime(2026, 6, 30, 12, 34, 56, tzinfo=timezone.utc)
    os.utime(image, (captured_at.timestamp(), captured_at.timestamp()))

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    timestamp = observation.timestamp
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    assert timestamp == captured_at
    artifacts = [
        json.loads(item.removeprefix("capture_artifacts:"))
        for item in json.loads(observation.details_json or "[]")
        if isinstance(item, str) and item.startswith("capture_artifacts:")
    ][0]
    assert artifacts["created_at"] == captured_at.isoformat()


@pytest.mark.asyncio
async def test_screenshot_folder_scan_prefers_recursive_path_timestamp(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    image = _write_screenshot(root / "2026" / "06" / "30", name="1782833902-144658000.png")
    stale_mtime = datetime(2026, 6, 29, 8, 0, 0, tzinfo=timezone.utc)
    os.utime(image, (stale_mtime.timestamp(), stale_mtime.timestamp()))
    captured_at = datetime.fromtimestamp(1782833902 + 144658000 / 1_000_000_000, timezone.utc)

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    timestamp = observation.timestamp
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    assert timestamp == captured_at
    artifacts = [
        json.loads(item.removeprefix("capture_artifacts:"))
        for item in json.loads(observation.details_json or "[]")
        if isinstance(item, str) and item.startswith("capture_artifacts:")
    ][0]
    assert artifacts["created_at"] == captured_at.isoformat()
    assert artifacts["created_at_source"] == "path"
    assert artifacts["relative_path"] == "2026/06/30/1782833902-144658000.png"


@pytest.mark.asyncio
async def test_screenshot_folder_scan_continues_past_newest_duplicates(async_db, client, tmp_path, monkeypatch):
    root = tmp_path / "screenshots"
    oldest = _write_screenshot(root, name="1782833900-000000000.png", data=b"oldest")
    newest = _write_screenshot(root, name="1782833902-000000000.png", data=b"newest")
    middle = _write_screenshot(root, name="1782833901-000000000.png", data=b"middle")
    monkeypatch.setattr("src.observer.screenshot_folder_source.analyze_screenshot_image", _no_semantic_analysis)

    first = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 2},
    )
    second = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 1},
    )

    assert first.status_code == 200
    assert first.json()["ingested"] == 2
    assert second.status_code == 200
    assert second.json()["scanned"] == 3
    assert second.json()["skipped_duplicates"] == 2
    assert second.json()["ingested"] == 1

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observations = result.scalars().all()

    assert len(observations) == 3
    assert {observation.window_title for observation in observations} == {
        newest.name,
        middle.name,
        oldest.name,
    }


@pytest.mark.asyncio
async def test_screenshot_folder_scan_serializes_concurrent_duplicate_checks(
    async_db, client, tmp_path, monkeypatch
):
    root = tmp_path / "screenshots"
    _write_screenshot(root, name="1782833900-000000000.png")
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.settings.screen_analysis_provider",
        "local-vlm",
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled",
        lambda: True,
    )

    first = asyncio.create_task(
        client.post(
            "/api/observer/screenshot-folder/scan",
            json={"screenshot_folder": str(root), "limit": 1},
        )
    )
    second = asyncio.create_task(
        client.post(
            "/api/observer/screenshot-folder/scan",
            json={"screenshot_folder": str(root), "limit": 1},
        )
    )
    first_resp, second_resp = await asyncio.gather(first, second)

    assert first_resp.status_code == 200
    assert second_resp.status_code == 200
    assert sorted([first_resp.json()["ingested"], second_resp.json()["ingested"]]) == [0, 1]
    assert sorted([first_resp.json()["skipped_duplicates"], second_resp.json()["skipped_duplicates"]]) == [0, 1]

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observations = result.scalars().all()

    assert len(observations) == 1


@pytest.mark.asyncio
async def test_screenshot_folder_scan_persists_local_vlm_semantic_analysis(
    async_db, client, tmp_path, monkeypatch
):
    root = tmp_path / "screenshots"
    image = _write_screenshot(root, name="capture-semantic.png", data=_sample_png())
    image_sha256 = hashlib.sha256(image.read_bytes()).hexdigest()
    calls = []

    async def fake_analyze_screenshot_image(image_path, artifacts):
        calls.append((image_path, artifacts))
        return ScreenshotAnalysis.model_validate(
            {
                "schema_version": "seraph.screenshot_analysis.v1",
                "prompt_version": "seraph.screenshot_analysis.prompt.v1",
                "summary": "The user is implementing screenshot ingestion in Seraph.",
                "detailed_observations": ["A code editor and tests are visible."],
                "activity_type": "coding",
                "project": "seraph",
                "applications": ["editor"],
                "visible_artifacts": ["test_observer_screen_artifacts.py"],
                "key_visible_text": ["screenshot-folder/scan"],
                "user_intent": "Wire screenshot folder images into analysis.",
                "goal_alignment": {
                    "status": "aligned",
                    "goal_refs": ["screenshot intelligence loop"],
                    "evidence": ["The visible file concerns screenshot ingestion."],
                    "needle_movement": "pushed",
                },
                "confidence": 0.86,
                "sensitive_content_seen": False,
                "privacy_notes": [],
                "report_tags": ["screenshots", "seraph"],
            }
        )

    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.analyze_screenshot_image",
        fake_analyze_screenshot_image,
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.settings.screen_analysis_provider",
        "local-vlm",
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled",
        lambda: True,
    )

    scan_resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert scan_resp.status_code == 200
    assert scan_resp.json()["ingested"] == 1
    assert calls == []

    from src.observer.screenshot_folder_source import analyze_pending_screenshot_folder_observations

    result = await analyze_pending_screenshot_folder_observations(limit=10)
    assert result.analyzed == 1
    assert calls
    assert calls[0][0] == image.resolve()
    assert calls[0][1]["image_sha256"] == image_sha256

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    stored_details = json.loads(observation.details_json or "[]")
    semantic_details = [
        json.loads(item.removeprefix("screenshot_analysis:"))
        for item in stored_details
        if isinstance(item, str) and item.startswith("screenshot_analysis:")
    ]
    assert semantic_details[0]["summary"] == "The user is implementing screenshot ingestion in Seraph."
    assert semantic_details[0]["goal_alignment"]["needle_movement"] == "pushed"

    analysis_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/analysis")
    assert analysis_resp.status_code == 200
    analysis = analysis_resp.json()["analysis"]
    assert analysis["semantic_status"] == "succeeded"
    assert analysis["semantic_status_detail"]["status"] == "succeeded"
    assert analysis["semantic_analysis"]["project"] == "seraph"
    assert analysis["semantic_analysis"]["activity_type"] == "coding"
    assert analysis["semantic_analysis"]["goal_alignment"]["status"] == "aligned"
    assert analysis["semantic_error"] is None


@pytest.mark.asyncio
async def test_screenshot_folder_scan_keeps_metadata_when_local_vlm_fails(
    async_db, client, tmp_path, monkeypatch
):
    from src.observer.screenshot_semantic_analysis import ScreenshotSemanticAnalysisError

    root = tmp_path / "screenshots"
    _write_screenshot(root, name="capture-failure.png")

    async def failing_analyze_screenshot_image(_image_path, _artifacts):
        raise ScreenshotSemanticAnalysisError("provider unavailable")

    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.analyze_screenshot_image",
        failing_analyze_screenshot_image,
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.settings.screen_analysis_provider",
        "local-vlm",
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled",
        lambda: True,
    )

    first = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )
    second = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert first.status_code == 200
    assert first.json()["ingested"] == 1
    assert first.json()["rejected"] == []
    assert second.status_code == 200
    assert second.json()["ingested"] == 0
    assert second.json()["skipped_duplicates"] == 1

    from src.observer.screenshot_folder_source import analyze_pending_screenshot_folder_observations

    result = await analyze_pending_screenshot_folder_observations(limit=10)
    assert result.failed == 1

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    stored_details = json.loads(observation.details_json or "[]")
    error_details = [
        json.loads(item.removeprefix("screenshot_analysis_error:"))
        for item in stored_details
        if isinstance(item, str) and item.startswith("screenshot_analysis_error:")
    ]
    assert error_details[0]["reason"] == "provider unavailable"

    analysis_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/analysis")
    assert analysis_resp.status_code == 200
    analysis = analysis_resp.json()["analysis"]
    assert analysis["semantic_status"] == "failed"
    assert analysis["semantic_status_detail"]["status"] == "failed"
    assert analysis["semantic_error"]["reason"] == "provider unavailable"
    assert analysis["semantic_analysis"] is None


@pytest.mark.asyncio
async def test_screenshot_folder_analysis_marks_missing_file_source_missing(
    async_db, client, tmp_path, monkeypatch
):
    root = tmp_path / "screenshots"
    image = _write_screenshot(root, name="capture-deleted.png")

    async def unexpected_analyze_screenshot_image(_image_path, _artifacts):
        raise AssertionError("missing screenshot source should not call the VLM")

    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.analyze_screenshot_image",
        unexpected_analyze_screenshot_image,
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.settings.screen_analysis_provider",
        "local-vlm",
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled",
        lambda: True,
    )

    scan_resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )
    assert scan_resp.status_code == 200
    image.unlink()

    from src.observer.screenshot_folder_source import analyze_pending_screenshot_folder_observations

    result = await analyze_pending_screenshot_folder_observations(limit=10)
    assert result.failed == 1

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    stored_details = json.loads(observation.details_json or "[]")
    status_details = [
        json.loads(item.removeprefix("screenshot_analysis_status:"))
        for item in stored_details
        if isinstance(item, str) and item.startswith("screenshot_analysis_status:")
    ]
    assert status_details[0]["status"] == "source_missing"
    assert status_details[0]["reason"] == "image file not found"


@pytest.mark.asyncio
async def test_screenshot_folder_reanalysis_requires_explicit_allowed_reason(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    _write_screenshot(root, name="capture-invalid-reason.png")

    scan = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )
    assert scan.status_code == 200
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    resp = await client.post(
        f"/api/observer/screen-artifacts/{observation.id}/reanalyze",
        json={"reanalysis_reason": "because I feel like it"},
    )

    assert resp.status_code == 422
    assert "prompt_version_changed" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_screenshot_folder_reanalysis_replaces_failed_status_without_duplicate_observation(
    async_db, client, tmp_path, monkeypatch
):
    from src.observer.screenshot_semantic_analysis import ScreenshotSemanticAnalysisError

    root = tmp_path / "screenshots"
    _write_screenshot(root, name="capture-retry.png")
    calls = {"count": 0}

    async def analyzer(image_path, artifacts):
        calls["count"] += 1
        if calls["count"] == 1:
            raise ScreenshotSemanticAnalysisError("provider unavailable")
        return ScreenshotAnalysis.model_validate(
            {
                "schema_version": "seraph.screenshot_analysis.v1",
                "prompt_version": "seraph.screenshot_analysis.prompt.v1",
                "summary": "The user recovered screenshot analysis.",
                "detailed_observations": ["The screenshot analysis retry succeeded."],
                "activity_type": "reviewing",
                "project": "seraph",
                "applications": ["editor"],
                "visible_artifacts": ["capture-retry.png"],
                "key_visible_text": ["reanalyze"],
                "user_intent": "Retry semantic screenshot analysis.",
                "goal_alignment": {
                    "status": "aligned",
                    "goal_refs": ["screenshot intelligence loop"],
                    "evidence": ["The reanalysis endpoint is being exercised."],
                    "needle_movement": "pushed",
                },
                "confidence": 0.8,
                "sensitive_content_seen": False,
                "privacy_notes": [],
                "report_tags": ["retry"],
            }
        )

    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.analyze_screenshot_image",
        analyzer,
    )
    monkeypatch.setattr("src.observer.screenshot_semantic_analysis.analyze_screenshot_image", analyzer)
    monkeypatch.setattr("src.observer.screenshot_semantic_analysis.settings.screen_analysis_provider", "local-vlm")
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled",
        lambda: True,
    )

    scan = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )
    assert scan.status_code == 200
    from src.observer.screenshot_folder_source import analyze_pending_screenshot_folder_observations

    analysis_result = await analyze_pending_screenshot_folder_observations(limit=10)
    assert analysis_result.failed == 1
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    retry = await client.post(
        f"/api/observer/screen-artifacts/{observation.id}/reanalyze",
        json={"reanalysis_reason": "provider_failure_retry"},
    )

    assert retry.status_code == 200
    analysis = retry.json()["analysis"]
    assert analysis["semantic_status"] == "succeeded"
    assert analysis["semantic_status_detail"]["reanalysis_reason"] == "provider_failure_retry"
    assert analysis["semantic_analysis"]["summary"] == "The user recovered screenshot analysis."
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observations = list(result.scalars().all())
    assert len(observations) == 1


@pytest.mark.asyncio
async def test_reanalyze_screen_artifact_returns_503_and_preserves_details_on_gpu_preemption(
    async_db, client, tmp_path, monkeypatch
):
    from src.model_fabric.gpu_admission import GPU_PREEMPTED_BY_INTERACTIVE_REASON
    from src.observer.screenshot_semantic_analysis import ScreenshotSemanticAnalysisPreemptedError

    root = tmp_path / "screenshots"
    _write_screenshot(root, name="capture-preempted.png")
    scan = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )
    assert scan.status_code == 200
    async with async_db() as db:
        observation = (await db.execute(select(ScreenObservation))).scalar_one()
        original_details_json = observation.details_json

    async def preempted_analyze(_image_path, _artifacts):
        raise ScreenshotSemanticAnalysisPreemptedError(GPU_PREEMPTED_BY_INTERACTIVE_REASON)

    monkeypatch.setattr("src.observer.screenshot_semantic_analysis.analyze_screenshot_image", preempted_analyze)

    response = await client.post(
        f"/api/observer/screen-artifacts/{observation.id}/reanalyze",
        json={"reanalysis_reason": "manual_operator_request"},
    )
    assert response.status_code == 503
    assert response.json()["detail"] == {
        "code": GPU_PREEMPTED_BY_INTERACTIVE_REASON,
        "error_reason": GPU_PREEMPTED_BY_INTERACTIVE_REASON,
        "retryable": True,
    }
    async with async_db() as db:
        reloaded = (await db.execute(select(ScreenObservation).where(ScreenObservation.id == observation.id))).scalar_one()
    assert reloaded.details_json == original_details_json


@pytest.mark.asyncio
async def test_screenshot_folder_analysis_marks_old_prompt_version_for_reanalysis(
    async_db, client, tmp_path
):
    root = tmp_path / "screenshots"
    image = _write_screenshot(root, name="capture-old-version.png")
    image_sha256 = hashlib.sha256(image.read_bytes()).hexdigest()
    artifacts = {
        "id": image_sha256[:16],
        "provider": "screenshot_folder",
        "source": "local_image_directory",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "screenshot_folder": str(root.resolve()),
        "image_path": str(image.resolve()),
        "image_sha256": image_sha256,
        "image_bytes": len(image.read_bytes()),
        "file_format": "png",
        "width": None,
        "height": None,
    }
    async with async_db() as db:
        db.add(
            ScreenObservation(
                app_name="Screenshot Folder",
                window_title=image.name,
                activity_type="screen",
                summary="Old analysis.",
                details_json=json.dumps(
                    [
                        f"screenshot_folder_image_sha256:{image_sha256}",
                        "capture_artifacts:" + json.dumps(artifacts, sort_keys=True, separators=(",", ":")),
                        "screenshot_analysis:"
                        + json.dumps(
                            {
                                "schema_version": "seraph.screenshot_analysis.v1",
                                "prompt_version": "old.prompt",
                                "summary": "Old prompt analysis.",
                                "detailed_observations": [],
                                "activity_type": "unknown",
                                "project": None,
                                "applications": [],
                                "visible_artifacts": [],
                                "key_visible_text": [],
                                "user_intent": "unknown",
                                "goal_alignment": {
                                    "status": "unknown",
                                    "goal_refs": [],
                                    "evidence": [],
                                    "needle_movement": "unknown",
                                },
                                "confidence": 0.1,
                                "sensitive_content_seen": False,
                                "privacy_notes": [],
                                "report_tags": [],
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        "screenshot_analysis_status:"
                        + json.dumps(
                            {
                                "status": "succeeded",
                                "provider": "local-vlm",
                                "model": None,
                                "schema_version": "seraph.screenshot_analysis.v1",
                                "prompt_version": "old.prompt",
                                "recorded_at": datetime.now(timezone.utc).isoformat(),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    ]
                ),
                timestamp=datetime.now(timezone.utc),
            )
        )

    analysis_resp = await client.get(f"/api/observer/screen-artifacts/{artifacts['id']}/analysis")
    assert analysis_resp.status_code == 404
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    analysis_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/analysis")
    assert analysis_resp.status_code == 200
    analysis = analysis_resp.json()["analysis"]
    assert analysis["semantic_status"] == "needs_reanalysis"


@pytest.mark.asyncio
async def test_screenshot_folder_scan_ignores_non_images(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    root.mkdir()
    (root / "notes.txt").write_text("not a screenshot", encoding="utf-8")

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["scanned"] == 0
    assert payload["ingested"] == 0
    assert payload["rejected"] == []
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        assert result.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_screenshot_folder_scan_ignores_temporary_write_files(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    root.mkdir()
    (root / "capture.png.tmp").write_bytes(b"in-progress screenshot")

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["scanned"] == 0
    assert payload["ingested"] == 0
    assert payload["rejected"] == []
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        assert result.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_screenshot_folder_scan_rejects_symlink_escape(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    root.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside screenshot")
    link = root / "linked-outside.png"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this filesystem")

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["scanned"] == 1
    assert payload["ingested"] == 0
    assert payload["skipped_duplicates"] == 0
    assert payload["rejected"] == [
        {"image_path": str(outside.resolve()), "reason": "image is outside screenshot folder root"}
    ]
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        assert result.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_screenshot_folder_scan_rejects_broad_workspace_root(client, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "capture.png").write_bytes(b"not a dedicated screenshot folder")
    monkeypatch.setattr("src.observer.screenshot_folder_source.settings.workspace_dir", str(workspace))

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(workspace), "limit": 10},
    )

    assert resp.status_code == 400
    assert "dedicated image directory" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_screenshot_folder_scan_rejects_legacy_artifact_root_request_key(client, tmp_path):
    root = tmp_path / "screenshots"
    root.mkdir()

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"artifact_root": str(root), "limit": 10},
    )

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_screenshot_folder_image_analysis_extracts_png_dimensions(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    image = _write_screenshot(root, name="capture-real.png", data=_sample_png())

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    analysis_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/analysis")
    assert analysis_resp.status_code == 200
    analysis = analysis_resp.json()["analysis"]
    assert analysis["file_format"] == "png"
    assert analysis["width"] == 1
    assert analysis["height"] == 1
    assert analysis["image_path"] == str(image.resolve())
    stored_details = json.loads(observation.details_json or "[]")
    artifact_details = [
        json.loads(item.removeprefix("capture_artifacts:"))
        for item in stored_details
        if isinstance(item, str) and item.startswith("capture_artifacts:")
    ][0]
    assert artifact_details["file_format"] == "png"
    assert artifact_details["width"] == 1
    assert artifact_details["height"] == 1
    assert observation.summary == "Screenshot image added from folder: capture-real.png (png, 1x1, 67 B)."


@pytest.mark.asyncio
async def test_screenshot_folder_scan_suppresses_visually_identical_byte_variants(
    async_db, client, tmp_path, monkeypatch
):
    root = tmp_path / "screenshots"
    newest = _write_screenshot(
        root,
        name="1782833901-000000000.png",
        data=_solid_png((20, 20, 20)),
    )
    oldest = _write_screenshot(
        root,
        name="1782833900-000000000.png",
        data=_solid_png((20, 20, 20)) + b"\nseraph-byte-variant",
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.settings.screen_analysis_provider",
        "local-vlm",
    )
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled",
        lambda: True,
    )

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    assert resp.json()["scanned"] == 2
    assert resp.json()["ingested"] == 1
    assert resp.json()["skipped_duplicates"] == 1

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    assert observation.window_title == newest.name
    assert observation.duration_s == 1
    details = json.loads(observation.details_json or "[]")
    visual_runs = [
        json.loads(item.removeprefix("screenshot_visual_run:"))
        for item in details
        if isinstance(item, str) and item.startswith("screenshot_visual_run:")
    ]
    assert visual_runs[0]["representative_path"] == str(newest.resolve())
    assert visual_runs[0]["first_seen"] == datetime.fromtimestamp(1782833900, timezone.utc).isoformat()
    assert visual_runs[0]["last_seen"] == datetime.fromtimestamp(1782833901, timezone.utc).isoformat()
    assert visual_runs[0]["suppressed_count"] == 1
    assert visual_runs[0]["latest_suppressed_path"] == str(oldest.resolve())
    assert visual_runs[0]["suppressed_reasons"]["near_visual_duplicate"] == 1

    from src.observer.screenshot_folder_source import analyze_pending_screenshot_folder_observations

    calls = []

    async def fake_analyze_screenshot_image(image_path, artifacts):
        calls.append((image_path, artifacts))
        return None

    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.analyze_screenshot_image",
        fake_analyze_screenshot_image,
    )

    analysis = await analyze_pending_screenshot_folder_observations(limit=10)
    assert analysis.scanned == 1
    assert len(calls) == 1
    assert calls[0][0] == newest.resolve()


@pytest.mark.asyncio
async def test_screenshot_folder_scan_keeps_obvious_visual_changes(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    _write_screenshot(root, name="1782833901-000000000.png", data=_solid_png((250, 250, 250)))
    _write_screenshot(root, name="1782833900-000000000.png", data=_solid_png((20, 20, 20)))

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    assert resp.json()["ingested"] == 2
    assert resp.json()["skipped_duplicates"] == 0

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observations = result.scalars().all()

    assert len(observations) == 2


@pytest.mark.asyncio
async def test_screenshot_folder_scan_does_not_suppress_across_intervening_change(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    _write_screenshot(root, name="1782833902-000000000.png", data=_solid_png((20, 20, 20)))
    _write_screenshot(root, name="1782833901-000000000.png", data=_solid_png((250, 250, 250)))
    _write_screenshot(
        root,
        name="1782833900-000000000.png",
        data=_solid_png((20, 20, 20)) + b"\nseraph-byte-variant",
    )

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    assert resp.json()["ingested"] == 3
    assert resp.json()["skipped_duplicates"] == 0

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observations = result.scalars().all()

    assert len(observations) == 3


@pytest.mark.asyncio
async def test_screenshot_folder_jpeg_artifact_uses_jpeg_media_type(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    _write_screenshot(root, name="capture.jpg")

    resp = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert resp.status_code == 200
    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    image_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/image")
    assert image_resp.status_code == 200
    assert image_resp.headers["content-type"] == "image/jpeg"


@pytest.mark.asyncio
async def test_screenshot_folder_scan_skips_duplicate_hash(async_db, client, tmp_path):
    root = tmp_path / "screenshots"
    _write_screenshot(root, name="capture-dupe.png")

    first = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )
    second = await client.post(
        "/api/observer/screenshot-folder/scan",
        json={"screenshot_folder": str(root), "limit": 10},
    )

    assert first.status_code == 200
    assert first.json()["ingested"] == 1
    assert second.status_code == 200
    assert second.json()["ingested"] == 0
    assert second.json()["skipped_duplicates"] == 1

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    details = json.loads(observation.details_json or "[]")
    visual_runs = [
        json.loads(item.removeprefix("screenshot_visual_run:"))
        for item in details
        if isinstance(item, str) and item.startswith("screenshot_visual_run:")
    ]
    assert visual_runs[0]["suppressed_count"] == 0
    assert "latest_suppressed_path" not in visual_runs[0]


@pytest.mark.asyncio
async def test_screenshot_folder_image_removed_after_scan_is_unavailable_not_an_error(
    async_db, client, tmp_path, monkeypatch
):
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(tmp_path / "archive"))
    root = tmp_path / "screenshots"
    image = _write_screenshot(root, name="capture-pruned.png", data=_sample_png())
    monkeypatch.setattr(
        "src.observer.screenshot_folder_source.screenshot_semantic_analysis_enabled",
        lambda: False,
    )
    scan = await client.post("/api/observer/screenshot-folder/scan", json={"screenshot_folder": str(root), "limit": 10})
    assert scan.status_code == 200
    async with async_db() as db:
        observation = (await db.execute(select(ScreenObservation))).scalar_one()
    stored_details_json = observation.details_json
    image.unlink()

    listing = await client.get("/api/observer/screen-artifacts")
    assert listing.status_code == 200
    [item] = listing.json()["items"]
    assert item["artifacts"]["image_available"] is False

    image_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/image")
    assert image_resp.status_code == 404
    assert image_resp.json()["detail"] == "Screen artifact file not found"

    analysis_resp = await client.get(f"/api/observer/screen-artifacts/{observation.id}/analysis")
    assert analysis_resp.status_code == 200
    analysis = analysis_resp.json()
    assert analysis["image_available"] is False
    assert analysis["analysis"]["image_available"] is False
    assert analysis["analysis"]["width"] == 1 and analysis["analysis"]["height"] == 1
    assert analysis["analysis"]["file_format"] == "png"
    assert analysis["analysis"]["image_bytes"] == len(_sample_png())
    assert analysis["analysis"]["image_path"] == str(image.resolve())
    assert any("no longer available" in note for note in analysis["analysis"]["notes"])

    reanalyze = await client.post(
        f"/api/observer/screen-artifacts/{observation.id}/reanalyze",
        json={"reanalysis_reason": "provider_failure_retry"},
    )
    assert reanalyze.status_code == 404
    async with async_db() as db:
        unchanged = (await db.execute(select(ScreenObservation))).scalar_one()
    assert unchanged.details_json == stored_details_json


@pytest.mark.asyncio
async def test_legacy_artifact_with_removed_files_returns_degraded_analysis(async_db, client, tmp_path, monkeypatch):
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(tmp_path))
    artifacts = {
        "id": "legacy-pruned",
        "image_path": str(tmp_path / "pruned.png"),
        "provider_output_path": str(tmp_path / "pruned.provider.txt"),
        "analysis_path": str(tmp_path / "pruned.analysis.json"),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    async with async_db() as db:
        observation = ScreenObservation(
            app_name="Legacy capture",
            activity_type="coding",
            project="seraph",
            summary="Legacy capture whose files retention removed",
            details_json=json.dumps(["capture_artifacts:" + json.dumps(artifacts)]),
        )
        db.add(observation)

    listing = await client.get("/api/observer/screen-artifacts")
    assert [item["artifacts"]["image_available"] for item in listing.json()["items"]] == [False]

    analysis = await client.get(f"/api/observer/screen-artifacts/{observation.id}/analysis")
    assert analysis.status_code == 200
    assert analysis.json() == {
        "provider": None,
        "summary": "Legacy capture whose files retention removed",
        "activity": "coding",
        "project": "seraph",
        "analysis": None,
        "analysis_available": False,
    }
    output = await client.get(f"/api/observer/screen-artifacts/{observation.id}/provider-output")
    assert output.status_code == 404
    image = await client.get(f"/api/observer/screen-artifacts/{observation.id}/image")
    assert image.status_code == 404


@pytest.mark.asyncio
async def test_one_malformed_artifact_path_does_not_break_the_list(async_db, client, tmp_path, monkeypatch):
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(tmp_path))
    good = tmp_path / "good.png"
    good.write_bytes(b"png bytes")
    rows = [
        {"id": "unknown-user", "image_path": "~seraph-no-such-user-1263/capture.png"},
        {"id": "nul-byte", "image_path": str(tmp_path / "bad\x00name.png")},
        {"id": "good", "image_path": str(good)},
    ]
    async with async_db() as db:
        for index, artifacts in enumerate(rows):
            db.add(
                ScreenObservation(
                    app_name=f"Capture {index}",
                    timestamp=datetime(2026, 11, 17, 12, index, tzinfo=timezone.utc),
                    details_json=json.dumps(["capture_artifacts:" + json.dumps(artifacts)]),
                )
            )

    listing = await client.get("/api/observer/screen-artifacts")

    assert listing.status_code == 200
    available = {item["artifacts"]["id"]: item["artifacts"]["image_available"] for item in listing.json()["items"]}
    assert available == {"unknown-user": False, "nul-byte": False, "good": True}


def _write_screenshot(root: Path, *, name: str, data: bytes = b"png bytes") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    image = root / name
    image.write_bytes(data)
    return image


async def _no_semantic_analysis(_image_path: Path, _artifacts: dict[str, object]):
    return None


def _sample_png() -> bytes:
    return bytes(
        [
            0x89,
            0x50,
            0x4E,
            0x47,
            0x0D,
            0x0A,
            0x1A,
            0x0A,
            0x00,
            0x00,
            0x00,
            0x0D,
            0x49,
            0x48,
            0x44,
            0x52,
            0x00,
            0x00,
            0x00,
            0x01,
            0x00,
            0x00,
            0x00,
            0x01,
            0x08,
            0x06,
            0x00,
            0x00,
            0x00,
            0x1F,
            0x15,
            0xC4,
            0x89,
            0x00,
            0x00,
            0x00,
            0x0A,
            0x49,
            0x44,
            0x41,
            0x54,
            0x78,
            0x9C,
            0x63,
            0x00,
            0x01,
            0x00,
            0x00,
            0x05,
            0x00,
            0x01,
            0x0D,
            0x0A,
            0x2D,
            0xB4,
            0x00,
            0x00,
            0x00,
            0x00,
            0x49,
            0x45,
            0x4E,
            0x44,
            0xAE,
            0x42,
            0x60,
            0x82,
        ]
    )


def _solid_png(color: tuple[int, int, int]) -> bytes:
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    image = Image.new("RGB", (8, 8), color)
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_remote_https_authenticated_owner_can_read_screen_artifacts_and_eod_reports(
    app, async_db, tmp_path, monkeypatch
):
    """#1778: Tailscale HTTPS owner sessions with stable enrolled identity may read artifacts & EOD reports,
    while mutating scan/reanalyze endpoints and non-Tailscale/plain-HTTP/unenrolled/unauthenticated requests stay 403.
    """
    from config.settings import settings
    from src.api.auth import _reset_login_throttle_for_tests
    from src.auth.service import AuthenticatedOperator

    password = "tailscale-owner-secret-1778"
    ts_host = "jupyter.tailc2cf6a.ts.net"
    https_origin = f"https://{ts_host}"
    http_origin = f"http://{ts_host}"
    other_https_origin = "https://example.com"

    _reset_login_throttle_for_tests()
    monkeypatch.setattr("src.api.observer.settings.screen_capture_archive_dir", str(tmp_path))
    monkeypatch.setattr("src.api.observer.settings.workspace_dir", str(tmp_path / "workspace"))
    monkeypatch.setattr(settings, "operator_auth_secret", password)
    monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
    monkeypatch.setattr(
        settings,
        "operator_auth_allowed_hosts",
        f"{ts_host},example.com,test,localhost,127.0.0.1",
    )
    monkeypatch.setattr(
        settings,
        "operator_auth_allowed_origins",
        f"{https_origin},{http_origin},{other_https_origin}",
    )
    monkeypatch.setattr(settings, "operator_auth_cookie_secure", False)

    try:
        https_transport = ASGITransport(app=app, client=("100.64.0.10", 53210))
        async with AsyncClient(transport=https_transport, base_url=https_origin) as https_client:
            login_resp = await https_client.post(
                "/api/auth/login",
                json={"password": password},
                headers={"Origin": https_origin},
            )
            assert login_resp.status_code == 200, login_resp.text
            token = login_resp.cookies.get(settings.operator_auth_cookie_name)
            assert token
            https_client.cookies.set(settings.operator_auth_cookie_name, token)

            # 1. Negative: remote Tailscale HTTPS without enrolled operator_identity_id -> 403
            assert (await https_client.get("/api/observer/screen-artifacts")).status_code == 403
            assert (await https_client.get("/api/reports/end-of-day")).status_code == 403

            # Enroll operator owner identity on the authenticated session
            enroll_resp = await https_client.post(
                "/api/auth/ownership/enroll",
                headers={"Origin": https_origin},
            )
            assert enroll_resp.status_code == 200, enroll_resp.text

            # 2. Positive: remote Tailscale HTTPS with enrolled stable owner session -> 200 on GET reads
            artifacts_resp = await https_client.get("/api/observer/screen-artifacts")
            assert artifacts_resp.status_code == 200, artifacts_resp.text

            eod_resp = await https_client.get("/api/reports/end-of-day")
            assert eod_resp.status_code == 200, eod_resp.text

            # 3. Negative: mutating scan and reanalyze endpoints remain strictly localhost-only -> 403
            scan_resp = await https_client.post(
                "/api/observer/screenshot-folder/scan",
                json={"screenshot_folder": str(tmp_path), "limit": 10},
                headers={"Origin": https_origin},
            )
            assert scan_resp.status_code == 403

            reanalyze_resp = await https_client.post(
                "/api/observer/screen-artifacts/obs-1/reanalyze",
                json={"reanalysis_reason": "manual_operator_request"},
                headers={"Origin": https_origin},
            )
            assert reanalyze_resp.status_code == 403

        # 4. Negative: non-Tailscale remote HTTPS peer -> 403
        non_ts_transport = ASGITransport(app=app, client=("203.0.113.10", 53212))
        async with AsyncClient(transport=non_ts_transport, base_url=other_https_origin) as non_ts_client:
            non_ts_client.cookies.set(settings.operator_auth_cookie_name, token)
            assert (await non_ts_client.get("/api/observer/screen-artifacts")).status_code == 403
            assert (await non_ts_client.get("/api/reports/end-of-day")).status_code == 403

        # 5. Negative: plain HTTP with spoofed X-Forwarded-Proto: https -> 403
        http_transport = ASGITransport(app=app, client=("100.64.0.10", 53211))
        async with AsyncClient(transport=http_transport, base_url=http_origin) as http_client:
            http_client.cookies.set(settings.operator_auth_cookie_name, token)

            http_artifacts = await http_client.get(
                "/api/observer/screen-artifacts",
                headers={"X-Forwarded-Proto": "https"},
            )
            assert http_artifacts.status_code == 403
            assert http_artifacts.json()["detail"] == "Screen artifacts are only available from localhost"

            http_eod = await http_client.get(
                "/api/reports/end-of-day",
                headers={"X-Forwarded-Proto": "https"},
            )
            assert http_eod.status_code == 403

        # 6. Negative: remote Tailscale HTTPS with non-stable ownership_continuity -> 403
        from src.auth import middleware as auth_middleware

        real_authenticate = auth_middleware.authenticate_token

        async def _legacy_continuity(raw_token: str, **kwargs):
            op = await real_authenticate(raw_token, **kwargs)
            assert op is not None
            return AuthenticatedOperator(
                session_id=op.session_id,
                principal=op.principal,
                idle_expires_at=op.idle_expires_at,
                absolute_expires_at=op.absolute_expires_at,
                _token_hash=op._token_hash,
                ownership_continuity="legacy_rebind_required",
                operator_identity_id=op.operator_identity_id,
            )

        monkeypatch.setattr(auth_middleware, "authenticate_token", _legacy_continuity)
        async with AsyncClient(transport=https_transport, base_url=https_origin) as legacy_client:
            legacy_client.cookies.set(settings.operator_auth_cookie_name, token)
            assert (await legacy_client.get("/api/observer/screen-artifacts")).status_code == 403
            assert (await legacy_client.get("/api/reports/end-of-day")).status_code == 403

        # 7. Negative: auth_enabled()=False remote HTTPS -> 403
        monkeypatch.setattr(auth_middleware, "authenticate_token", real_authenticate)
        monkeypatch.setattr(settings, "operator_auth_secret", "")
        monkeypatch.setattr(settings, "operator_auth_secret_hash", "")
        async with AsyncClient(transport=https_transport, base_url=https_origin) as no_auth_client:
            assert (await no_auth_client.get("/api/observer/screen-artifacts")).status_code == 403
            assert (await no_auth_client.get("/api/reports/end-of-day")).status_code == 403
    finally:
        _reset_login_throttle_for_tests()

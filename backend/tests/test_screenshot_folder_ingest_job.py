import hashlib
import json
from pathlib import Path

import pytest
from sqlmodel import select

from src.db.models import ScreenObservation


@pytest.mark.asyncio
async def test_screenshot_folder_ingest_job_reads_images_from_configured_folder(async_db, tmp_path, monkeypatch):
    from src.scheduler.jobs.screenshot_folder_ingest import run_screenshot_folder_ingest

    root = tmp_path / "screenshots"
    image = _write_screenshot(root, "job-capture.png")
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(root))
    monkeypatch.setattr("src.scheduler.jobs.screenshot_folder_ingest.settings.screenshot_folder_ingest_enabled", True)
    monkeypatch.setattr("src.scheduler.jobs.screenshot_folder_ingest.settings.screenshot_folder_ingest_limit", 20)

    await run_screenshot_folder_ingest()

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        observation = result.scalar_one()

    image_sha256 = hashlib.sha256(image.read_bytes()).hexdigest()
    details = json.loads(observation.details_json or "[]")
    assert observation.app_name == "Screenshot Folder"
    assert observation.window_title == "job-capture.png"
    assert f"screenshot_folder_image_sha256:{image_sha256}" in details
    artifact_payloads = [
        json.loads(item.removeprefix("capture_artifacts:"))
        for item in details
        if isinstance(item, str) and item.startswith("capture_artifacts:")
    ]
    assert artifact_payloads[0]["provider"] == "screenshot_folder"
    assert artifact_payloads[0]["source"] == "local_image_directory"
    assert artifact_payloads[0]["screenshot_folder"] == str(root.resolve())
    assert "artifact_root" not in artifact_payloads[0]
    assert artifact_payloads[0]["image_path"] == str(image.resolve())
    assert "manifest" not in json.dumps(artifact_payloads[0]).lower()


@pytest.mark.asyncio
async def test_screenshot_folder_ingest_job_respects_disabled_setting(async_db, tmp_path, monkeypatch):
    from src.scheduler.jobs.screenshot_folder_ingest import run_screenshot_folder_ingest

    root = tmp_path / "screenshots"
    _write_screenshot(root, "disabled.png")
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(root))
    monkeypatch.setattr("src.scheduler.jobs.screenshot_folder_ingest.settings.screenshot_folder_ingest_enabled", False)

    await run_screenshot_folder_ingest()

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        assert result.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_screenshot_folder_ingest_job_uses_configured_limit(async_db, tmp_path, monkeypatch):
    from src.scheduler.jobs.screenshot_folder_ingest import run_screenshot_folder_ingest

    root = tmp_path / "screenshots"
    for index in range(12):
        _write_screenshot(root, f"capture-{index:02d}.png")
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(root))
    monkeypatch.setattr("src.scheduler.jobs.screenshot_folder_ingest.settings.screenshot_folder_ingest_enabled", True)
    monkeypatch.setattr("src.scheduler.jobs.screenshot_folder_ingest.settings.screenshot_folder_ingest_limit", 20)

    await run_screenshot_folder_ingest()

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        assert len(result.scalars().all()) == 12


@pytest.mark.asyncio
async def test_legacy_capture_settings_do_not_affect_folder_ingest_or_duplicates(async_db, tmp_path, monkeypatch):
    """#664: the deprecated capture fields never limit or archive folder ingestion."""
    from src.scheduler.jobs.screenshot_folder_ingest import run_screenshot_folder_ingest

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "screen-analysis-settings.json").write_text(
        json.dumps(
            {
                "preserve_captures": True,
                "archive_dir": str(tmp_path / "legacy-archive"),
                "min_seconds_between_captures": 86_400,
                "max_daily_captures": 1,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("src.scheduler.jobs.screenshot_folder_ingest.settings.workspace_dir", str(workspace))
    root = tmp_path / "screenshots"
    for index in range(3):
        _write_screenshot(root, f"legacy-{index}.png")
    monkeypatch.setenv("SERAPH_SCREENSHOT_FOLDER", str(root))
    monkeypatch.setattr("src.scheduler.jobs.screenshot_folder_ingest.settings.screenshot_folder_ingest_enabled", True)
    monkeypatch.setattr("src.scheduler.jobs.screenshot_folder_ingest.settings.screenshot_folder_ingest_limit", 20)

    await run_screenshot_folder_ingest()
    # A second pass over the same images is deduplicated as before.
    await run_screenshot_folder_ingest()

    async with async_db() as db:
        result = await db.execute(select(ScreenObservation))
        assert sorted(row.window_title for row in result.scalars().all()) == [
            "legacy-0.png",
            "legacy-1.png",
            "legacy-2.png",
        ]
    assert not (tmp_path / "legacy-archive").exists()


def _write_screenshot(root: Path, name: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    image = root / name
    image.write_bytes(f"scheduled screenshot {name}".encode())
    return image

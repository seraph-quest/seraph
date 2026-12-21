"""Local screenshot-folder scanning for screen observations."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import and_, case, not_, or_, update
from sqlalchemy.exc import OperationalError
from sqlmodel import col, select

from config.settings import settings
from src.audit.runtime import log_integration_event
from src.db.engine import get_session
from src.db.models import ScreenObservation
from src.model_fabric import NoCompliantModelRouteError
from src.model_fabric.remote_inference_admission import RemoteInferenceAdmissionError
from src.observer.image_metadata import image_metadata_label, local_image_metadata
from src.observer.screen_analysis_settings import effective_delete_after_analysis
from src.observer.screen_repository import screen_observation_repo
from src.model_fabric.gpu_admission import GpuPreemptedError, current_preemptible_lease
from src.observer.screenshot_semantic_analysis import (
    ScreenshotSemanticAnalysisError,
    ScreenshotSemanticAnalysisPreemptedError,
    analyze_screenshot_image,
    screenshot_analysis_detail,
    screenshot_analysis_error_detail,
    screenshot_analysis_status_detail,
    semantic_analysis_status_from_details,
    screenshot_semantic_analysis_enabled,
)

logger = logging.getLogger(__name__)


class ScreenshotFolderImageError(ValueError):
    """Raised when a screenshot-folder image is unsafe or unsupported."""


class ScreenshotFolderPersistenceError(RuntimeError):
    """Raised when Seraph cannot persist screenshot-folder analysis state."""


@dataclass(frozen=True)
class ScreenshotFolderScanResult:
    scanned: int
    ingested: int
    skipped_duplicates: int
    rejected: list[dict[str, str]]


@dataclass(frozen=True)
class ScreenshotFolderAnalysisResult:
    scanned: int
    analyzed: int
    failed: int
    skipped: int
    # Of ``failed``: the image was deleted before its analysis, which says nothing about the model.
    source_missing: int = 0


SUPPORTED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg"}
SCREENSHOT_FOLDER_PROVIDER = "screenshot_folder"
SCREENSHOT_FOLDER_APP_NAME = "Screenshot Folder"
# Authenticated daemon uploads (ADR-035) live in this private subdirectory of
# the governed screenshot folder. Folder scans skip it: uploads are ingested
# only through the upload endpoint, with their real capture metadata.
LOCAL_CAPTURE_UPLOAD_DIRNAME = ".seraph-daemon-captures"
LOCAL_CAPTURE_SOURCE = "daemon_local_upload"
LOCAL_CAPTURE_ID_PREFIX = "daemon_capture_id:"
LOCAL_ANALYSIS_PREFIX = "local_analysis:"
LOCAL_ANALYSIS_TEXT_MAX_CHARS = 8 * 1024
SCREENSHOT_FOLDER_HASH_PREFIX = "screenshot_folder_image_sha256"
SCREENSHOT_VISUAL_RUN_PREFIX = "screenshot_visual_run:"
SCREENSHOT_FOLDER_ENV = "SERAPH_SCREENSHOT_FOLDER"
_SCAN_LOCK = asyncio.Lock()
_MAX_ANALYSIS_ATTEMPTS = 3
_FAILED_ANALYSIS_RETRY_AFTER = timedelta(minutes=2)
_VISUAL_DEDUPE_VERSION = "seraph.screenshot_visual_dedupe.v1"
_VISUAL_FINGERPRINT_SIZE = 8
_VISUAL_DUPLICATE_MAX_DISTANCE = 2
_VISUAL_DEDUPE_REFRESH_AFTER = timedelta(minutes=10)
_DB_LOCK_RETRY_ATTEMPTS = 3
_DB_LOCK_RETRY_BASE_DELAY_SECONDS = 0.05
_PERSISTENCE_STATS = {
    "db_lock_retries": 0,
    "db_lock_failures": 0,
    "selection_db_lock_retries": 0,
    "selection_db_lock_failures": 0,
    "persistence_db_lock_retries": 0,
    "persistence_db_lock_failures": 0,
}


def resolve_screenshot_folder(configured: str | None = None) -> Path:
    """Resolve Seraph's local screenshot folder."""
    if configured and configured.strip():
        return Path(configured).expanduser().resolve()
    env_root = os.environ.get(SCREENSHOT_FOLDER_ENV, "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    screen_analysis_path = Path(settings.workspace_dir).expanduser().resolve() / "screen-analysis-settings.json"
    if screen_analysis_path.exists():
        try:
            payload = json.loads(screen_analysis_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        if isinstance(payload, dict):
            settings_root = str(payload.get("screenshot_folder") or "").strip()
            if settings_root:
                return Path(settings_root).expanduser().resolve()
    return Path(settings.workspace_dir).expanduser().resolve() / "artifacts" / "screenshot-folder"


def screenshot_folder_persistence_status() -> dict[str, int]:
    """Return process-local DB lock/backoff counters for operator-visible status."""
    return dict(_PERSISTENCE_STATS)


def local_analysis_from_details(details: list[object]) -> dict[str, object] | None:
    """Return the bounded on-device analysis a daemon upload carried, if any.

    This is text the daemon produced locally (Apple Vision OCR or an
    explicitly selected local provider); it never contains image bytes.
    """
    for item in details:
        if not (isinstance(item, str) and item.startswith(LOCAL_ANALYSIS_PREFIX)):
            continue
        try:
            payload = json.loads(item.removeprefix(LOCAL_ANALYSIS_PREFIX))
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict):
            return None
        bounded: dict[str, object] = {}
        for key in ("provider", "activity", "project", "summary"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                bounded[key] = value[:512]
        text = payload.get("text")
        if isinstance(text, str) and text.strip():
            bounded["text"] = text[:LOCAL_ANALYSIS_TEXT_MAX_CHARS]
        raw_details = payload.get("details")
        if isinstance(raw_details, list):
            bounded["details"] = [str(entry)[:256] for entry in raw_details if isinstance(entry, str)][:16]
        return bounded or None
    return None


def screenshot_pipeline_filter():
    """SQL filter for rows owned by the screenshot pipeline.

    Folder images carry the ``Screenshot Folder`` app name; authenticated
    daemon uploads keep their real app name and are identified by their
    capture-id marker instead.
    """
    return or_(
        col(ScreenObservation.app_name) == SCREENSHOT_FOLDER_APP_NAME,
        col(ScreenObservation.details_json).contains(f'"{LOCAL_CAPTURE_ID_PREFIX}', autoescape=True),
    )


def screenshot_ingest_lock() -> asyncio.Lock:
    """Serialize folder scans and daemon uploads over the shared dedupe state."""
    return _SCAN_LOCK


async def scan_screenshot_folder(root: Path, *, limit: int = 100) -> ScreenshotFolderScanResult:
    """Scan a local screenshot directory and persist new images as observations."""
    async with _SCAN_LOCK:
        screenshot_root = root.expanduser().resolve()
        validate_screenshot_folder_root(screenshot_root)
        ingest_limit = max(limit, 1)
        image_paths = await asyncio.to_thread(_image_paths, screenshot_root)
        scanned = 0
        ingested = 0
        skipped = 0
        rejected: list[dict[str, str]] = []

        for image_path in image_paths:
            if ingested >= ingest_limit:
                break
            scanned += 1
            await asyncio.sleep(0)
            try:
                decision = await build_image_observation(image_path, screenshot_root)
                if decision.observation is None:
                    skipped += 1
                    if (
                        decision.reason in {"exact_hash_duplicate", "near_visual_duplicate"}
                        and effective_delete_after_analysis()
                    ):
                        deleted, delete_error = await asyncio.to_thread(
                            _delete_screenshot_file_safely,
                            image_path,
                            root=screenshot_root,
                        )
                        if not deleted and delete_error:
                            logger.warning(
                                "screenshot_folder_scan: failed to delete duplicate %s (%s)",
                                image_path.name,
                                delete_error,
                            )
                    continue
                await screen_observation_repo.create(**decision.observation)
                ingested += 1
            except Exception as exc:
                rejected.append({"image_path": str(image_path.resolve()), "reason": str(exc)})

        await log_integration_event(
            integration_type="screenshot_folder",
            name="screenshot_scan",
            outcome="succeeded" if not rejected else "degraded",
            details={
                "screenshot_folder": str(screenshot_root),
                "scanned": scanned,
                "ingested": ingested,
                "skipped_duplicates": skipped,
                "rejected_count": len(rejected),
            },
        )
        return ScreenshotFolderScanResult(
            scanned=scanned,
            ingested=ingested,
            skipped_duplicates=skipped,
            rejected=rejected,
        )


async def analyze_pending_screenshot_folder_observations(
    *,
    limit: int = 5,
    concurrency: int = 1,
) -> ScreenshotFolderAnalysisResult:
    """Analyze already-ingested screenshot-folder observations without blocking folder scans."""
    analysis_limit = max(limit, 1)
    worker_limit = max(concurrency, 1)

    if not screenshot_semantic_analysis_enabled():
        blocked = await _mark_pending_observations_blocked(
            reason="remote_inference_blocked:configuration_required"
        )
        return ScreenshotFolderAnalysisResult(scanned=blocked, analyzed=0, failed=0, skipped=blocked)

    candidates = await _select_analysis_candidates_with_retry(limit=analysis_limit * 20)
    observations = [
        observation
        for observation in candidates
        if _analysis_candidate_ready(_observation_details(observation))
    ][:analysis_limit]
    logger.info(
        "screenshot_folder_analysis: selected %d pending observations (limit=%d concurrency=%d)",
        len(observations),
        analysis_limit,
        worker_limit,
    )

    semaphore = asyncio.Semaphore(worker_limit)
    source_missing = 0
    preempted = False

    async def analyze_one(observation: ScreenObservation) -> tuple[bool, bool, bool]:
        nonlocal source_missing, preempted
        lease = current_preemptible_lease()
        if preempted or (lease is not None and lease.preemption_requested):
            preempted = True
            return False, False, True
        details = _observation_details(observation)
        artifacts = _capture_artifacts_from_details(details)
        if not artifacts:
            return False, False, True

        raw_image_path = Path(str(artifacts.get("image_path") or "")).expanduser()
        image_path = raw_image_path.resolve()
        artifact_root = (
            Path(str(artifacts.get("screenshot_folder") or "")).expanduser().resolve()
            if str(artifacts.get("screenshot_folder") or "").strip()
            else resolve_screenshot_folder()
        )
        analysis = None
        failed_reason: str | None = None
        status_override: str | None = None
        try:
            if not image_path.is_file():
                status_override = "source_missing"
                source_missing += 1
                raise ScreenshotFolderImageError("image file not found")
            async with semaphore:
                lease = current_preemptible_lease()
                if preempted or (lease is not None and lease.preemption_requested):
                    preempted = True
                    return False, False, True
                logger.info("screenshot_folder_analysis: analyzing %s", image_path.name)
                analysis = await analyze_screenshot_image(image_path, artifacts)
                logger.info("screenshot_folder_analysis: analyzed %s", image_path.name)
            details = _replace_analysis_details(
                details,
                analysis=analysis,
                error_reason=None if analysis is not None else "provider not configured",
            )
        except (GpuPreemptedError, ScreenshotSemanticAnalysisPreemptedError):
            # Yield cleanly without overwriting the observation status so pending
            # items resume on the next run while already-analyzed items stay saved.
            preempted = True
            logger.info("screenshot_folder_analysis: yielded %s to interactive chat", image_path.name)
            return False, False, True
        except (
            OSError,
            ScreenshotFolderImageError,
            ScreenshotSemanticAnalysisError,
            NoCompliantModelRouteError,
            RemoteInferenceAdmissionError,
        ) as exc:
            failed_reason = str(exc)
            logger.warning("screenshot_folder_analysis: failed %s: %s", image_path.name, failed_reason)
            if status_override is None and _is_blocked_analysis_error(exc):
                status_override = "blocked"
            details = _replace_analysis_details(
                details,
                analysis=None,
                error_reason=str(exc),
                status=status_override or "failed",
            )

        try:
            await _persist_analysis_details_with_retry(observation.id, details)
        except ScreenshotFolderPersistenceError as exc:
            logger.warning(
                "screenshot_folder_analysis: failed to persist %s: %s",
                image_path.name,
                exc,
            )
            return False, True, False
        if analysis is not None:
            if effective_delete_after_analysis():
                async with screenshot_ingest_lock():
                    deleted, delete_error = await asyncio.to_thread(
                        _delete_screenshot_file_safely,
                        raw_image_path,
                        root=artifact_root,
                    )
                details = _record_image_deletion_details(
                    details,
                    deleted=deleted,
                    delete_error=delete_error,
                )
                try:
                    await _persist_analysis_details_with_retry(observation.id, details)
                except ScreenshotFolderPersistenceError as exc:
                    logger.warning(
                        "screenshot_folder_analysis: failed to persist image deletion state for %s: %s",
                        image_path.name,
                        exc,
                    )
            return True, False, False
        if failed_reason is not None:
            return False, True, False
        return False, False, True

    results = await asyncio.gather(*(analyze_one(observation) for observation in observations))
    analyzed = sum(1 for item in results if item[0])
    failed = sum(1 for item in results if item[1])
    skipped = sum(1 for item in results if item[2])

    return ScreenshotFolderAnalysisResult(scanned=len(observations), analyzed=analyzed, failed=failed, skipped=skipped,
                                          source_missing=source_missing)


def _is_blocked_analysis_error(error: BaseException) -> bool:
    """Classify policy/admission denials separately from provider failures."""
    if isinstance(error, RemoteInferenceAdmissionError):
        return True
    if isinstance(error, NoCompliantModelRouteError):
        return True
    return isinstance(error, ScreenshotSemanticAnalysisError) and str(error).startswith(
        "remote_inference_blocked:"
    )


async def _select_analysis_candidates_with_retry(*, limit: int | None) -> list[ScreenObservation]:
    for attempt in range(_DB_LOCK_RETRY_ATTEMPTS):
        try:
            async with get_session() as db:
                status_priority = case(
                    (_pending_or_reanalysis_status_filter(), 0),
                    else_=1,
                )
                statement = (
                    select(ScreenObservation)
                    .where(screenshot_pipeline_filter())
                    .where(col(ScreenObservation.details_json).contains("capture_artifacts:"))
                    .where(col(ScreenObservation.details_json).contains(SCREENSHOT_FOLDER_PROVIDER))
                    .where(_analysis_candidate_status_filter())
                    .order_by(status_priority.asc(), col(ScreenObservation.timestamp).asc())
                )
                if limit is not None:
                    statement = statement.limit(limit)
                result = await db.execute(statement)
                return list(result.scalars().all())
        except OperationalError as exc:
            if not _is_database_locked(exc):
                raise
            await _record_db_lock_retry(
                attempt=attempt,
                retry_key="selection_db_lock_retries",
                failure_key="selection_db_lock_failures",
            )
    raise ScreenshotFolderPersistenceError("database is locked while selecting pending screenshot analysis")


async def _persist_analysis_details_with_retry(observation_id: str, details: list[str]) -> None:
    details_json = json.dumps(details)
    for attempt in range(_DB_LOCK_RETRY_ATTEMPTS):
        try:
            async with get_session() as db:
                await db.execute(
                    update(ScreenObservation)
                    .where(ScreenObservation.id == observation_id)
                    .values(details_json=details_json)
                )
            return
        except OperationalError as exc:
            if not _is_database_locked(exc):
                raise
            await _record_db_lock_retry(
                attempt=attempt,
                retry_key="persistence_db_lock_retries",
                failure_key="persistence_db_lock_failures",
            )
    raise ScreenshotFolderPersistenceError("database is locked while saving screenshot analysis")


async def _record_db_lock_retry(*, attempt: int, retry_key: str, failure_key: str) -> None:
    _PERSISTENCE_STATS["db_lock_retries"] += 1
    _PERSISTENCE_STATS[retry_key] += 1
    if attempt >= _DB_LOCK_RETRY_ATTEMPTS - 1:
        _PERSISTENCE_STATS["db_lock_failures"] += 1
        _PERSISTENCE_STATS[failure_key] += 1
        return
    await asyncio.sleep(_DB_LOCK_RETRY_BASE_DELAY_SECONDS * (2**attempt))


def _is_database_locked(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "database is locked" in message or "database table is locked" in message


def validate_screenshot_folder_root(root: Path) -> None:
    """Reject roots that are too broad to be a dedicated screenshot folder."""
    dangerous_roots = _dangerous_scan_roots()
    if root in dangerous_roots:
        raise ScreenshotFolderImageError(
            "Screenshot folder must be a dedicated image directory, not a broad home, "
            "desktop, downloads, workspace, or filesystem root"
        )


def _dangerous_scan_roots() -> set[Path]:
    roots: set[Path] = {Path("/").resolve()}
    for candidate in (
        Path.home(),
        Path.home() / "Desktop",
        Path.home() / "Downloads",
        Path(settings.workspace_dir).expanduser(),
    ):
        try:
            roots.add(candidate.resolve())
        except OSError:
            continue
    return roots


def _image_paths(root: Path) -> list[Path]:
    if not root.exists() or not root.is_dir():
        return []
    upload_root = root / LOCAL_CAPTURE_UPLOAD_DIRNAME
    return sorted(
        (
            path
            for path in root.rglob("*")
            if path.is_file()
            and path.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
            and not path.is_relative_to(upload_root)
        ),
        key=lambda path: _capture_timestamp(path, root)[0].timestamp(),
        reverse=True,
    )


@dataclass(frozen=True)
class ImageObservationDecision:
    """Outcome of the shared screenshot ingest/dedupe path.

    ``observation`` is set only when a new representative observation should be
    persisted.  Otherwise ``reason`` names why it was skipped: the same file was
    already ingested, or it was suppressed as an exact-hash or near-visual
    duplicate of an existing representative (whose visual run was extended).
    """

    observation: dict[str, object] | None
    reason: str
    image_sha256: str
    existing_observation_id: str | None = None


@dataclass(frozen=True)
class ImageCaptureContext:
    """Real capture metadata for images that did not come from folder scans."""

    app_name: str
    window_title: str
    captured_at: datetime
    source: str
    extra_artifacts: dict[str, object]
    extra_details: tuple[str, ...] = ()
    summary: str | None = None


async def _image_to_observation(image_path: Path, root: Path) -> dict[str, object] | None:
    decision = await build_image_observation(image_path, root)
    return decision.observation


async def build_image_observation(
    image_path: Path,
    root: Path,
    *,
    capture: ImageCaptureContext | None = None,
) -> ImageObservationDecision:
    """Shared ingest/dedupe for folder images and authenticated daemon uploads.

    Folder scans pass no ``capture`` and keep their historical identity
    (``Screenshot Folder``, filename title, filename/mtime timestamp).  The
    daemon upload passes the real app name, window title and capture time.
    Both paths share exact-hash and near-visual dedupe and queue the same
    pending marker for the governed vision analysis job.
    """
    resolved = image_path.resolve()
    if not resolved.is_relative_to(root):
        raise ScreenshotFolderImageError("image is outside screenshot folder root")
    if resolved.suffix.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
        raise ScreenshotFolderImageError("unsupported image type")
    if not resolved.is_file():
        raise ScreenshotFolderImageError("image file not found")

    stat = resolved.stat()
    metadata = await asyncio.to_thread(local_image_metadata, resolved)
    if capture is None:
        captured_at, captured_at_source = _capture_timestamp(resolved, root)
        app_name = SCREENSHOT_FOLDER_APP_NAME
        window_title = resolved.name
        source = "local_image_directory"
    else:
        captured_at, captured_at_source = capture.captured_at, "capture_metadata"
        app_name = capture.app_name
        window_title = capture.window_title
        source = capture.source
    relative_path = resolved.relative_to(root).as_posix()

    image_sha256 = await asyncio.to_thread(_sha256_file, resolved)
    existing_duplicate = await _image_already_ingested(image_sha256)
    if existing_duplicate is not None:
        duplicate_details = _observation_details(existing_duplicate)
        duplicate_artifacts = _capture_artifacts_from_details(duplicate_details) or {}
        duplicate_path = Path(str(duplicate_artifacts.get("image_path") or "")).expanduser().resolve()
        if duplicate_path == resolved:
            return ImageObservationDecision(
                observation=None,
                reason="already_ingested",
                image_sha256=image_sha256,
                existing_observation_id=existing_duplicate.id,
            )
        await _extend_visual_run(
            existing_duplicate,
            suppressed_path=resolved,
            suppressed_at=captured_at,
            reason="exact_hash_duplicate",
        )
        return ImageObservationDecision(
            observation=None,
            reason="exact_hash_duplicate",
            image_sha256=image_sha256,
            existing_observation_id=existing_duplicate.id,
        )

    visual_fingerprint = await asyncio.to_thread(_visual_fingerprint, resolved)
    visual_duplicate = await _current_visual_duplicate(
        root=root,
        app_name=app_name,
        captured_at=captured_at,
        image_path=resolved,
        metadata=metadata,
        visual_fingerprint=visual_fingerprint,
    )
    if visual_duplicate is not None:
        await _extend_visual_run(
            visual_duplicate,
            suppressed_path=resolved,
            suppressed_at=captured_at,
            reason="near_visual_duplicate",
        )
        return ImageObservationDecision(
            observation=None,
            reason="near_visual_duplicate",
            image_sha256=image_sha256,
            existing_observation_id=visual_duplicate.id,
        )

    capture_id = image_sha256[:16]
    artifacts: dict[str, object] = {
        "id": capture_id,
        "provider": SCREENSHOT_FOLDER_PROVIDER,
        "source": source,
        "created_at": captured_at.isoformat(),
        "created_at_source": captured_at_source,
        "screenshot_folder": str(root),
        "image_path": str(resolved),
        "relative_path": relative_path,
        "image_sha256": image_sha256,
        "image_bytes": stat.st_size,
        "file_format": metadata.get("file_format"),
        "width": metadata.get("width"),
        "height": metadata.get("height"),
    }
    if capture is not None:
        for key, value in capture.extra_artifacts.items():
            artifacts.setdefault(key, value)
    if visual_fingerprint is not None:
        artifacts["visual_fingerprint"] = visual_fingerprint
        artifacts["visual_dedupe_version"] = _VISUAL_DEDUPE_VERSION
    details = [
        f"{SCREENSHOT_FOLDER_HASH_PREFIX}:{image_sha256}",
        "capture_artifacts:" + json.dumps(artifacts, sort_keys=True, separators=(",", ":")),
        SCREENSHOT_VISUAL_RUN_PREFIX
        + json.dumps(
            {
                "schema_version": _VISUAL_DEDUPE_VERSION,
                "representative_path": str(resolved),
                "first_seen": captured_at.isoformat(),
                "last_seen": captured_at.isoformat(),
                "suppressed_count": 0,
                "suppressed_reasons": {},
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    ]
    if capture is not None:
        details.extend(capture.extra_details)
    if screenshot_semantic_analysis_enabled():
        details.append(screenshot_analysis_status_detail("pending", reason="queued_for_analysis"))
    else:
        blocked_reason = "remote_inference_blocked:configuration_required"
        details.append(screenshot_analysis_error_detail(blocked_reason))
        details.append(screenshot_analysis_status_detail("blocked", reason=blocked_reason))
    metadata_label = image_metadata_label(metadata)
    summary_suffix = f" ({metadata_label})" if metadata_label else ""
    if capture is not None and capture.summary:
        summary = capture.summary
    else:
        summary = f"Screenshot image added from folder: {resolved.name}{summary_suffix}."
    return ImageObservationDecision(
        observation={
            "app_name": app_name,
            "window_title": window_title,
            "activity_type": "screen",
            "project": None,
            "summary": summary,
            "details": details,
            "blocked": False,
            "timestamp": captured_at,
        },
        reason="ingested",
        image_sha256=image_sha256,
    )


def _capture_timestamp(image_path: Path, root: Path) -> tuple[datetime, str]:
    relative = image_path.relative_to(root)
    for part in (image_path.stem, *reversed(relative.parts[:-1])):
        parsed = _parse_capture_timestamp_token(part)
        if parsed is not None:
            return parsed, "path"
    return datetime.fromtimestamp(image_path.stat().st_mtime, timezone.utc), "file_mtime"


def _parse_capture_timestamp_token(token: str) -> datetime | None:
    seconds_part, separator, fractional_part = token.partition("-")
    if not separator or not seconds_part.isdigit() or not fractional_part.isdigit():
        return None
    try:
        seconds = int(seconds_part)
        fractional = int(fractional_part[:9].ljust(9, "0"))
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return datetime.fromtimestamp(seconds + fractional / 1_000_000_000, timezone.utc)


async def _image_already_ingested(image_sha256: str) -> ScreenObservation | None:
    marker = f"{SCREENSHOT_FOLDER_HASH_PREFIX}:{image_sha256}"
    async with get_session() as db:
        result = await db.execute(
            select(ScreenObservation)
            .where(col(ScreenObservation.details_json).contains(marker))
            .order_by(col(ScreenObservation.timestamp).desc())
            .limit(1)
        )
        return result.scalar_one_or_none()


async def _current_visual_duplicate(
    *,
    root: Path,
    app_name: str = SCREENSHOT_FOLDER_APP_NAME,
    captured_at: datetime,
    image_path: Path,
    metadata: dict[str, object],
    visual_fingerprint: str | None,
) -> ScreenObservation | None:
    if visual_fingerprint is None:
        return None
    async with get_session() as db:
        base_query = (
            select(ScreenObservation)
            .where(col(ScreenObservation.blocked) == False)  # noqa: E712
            .where(col(ScreenObservation.app_name) == app_name)
            .where(col(ScreenObservation.details_json).contains("capture_artifacts:"))
            .where(col(ScreenObservation.details_json).contains(SCREENSHOT_FOLDER_PROVIDER))
        )
        result = await db.execute(
            base_query
            .where(col(ScreenObservation.timestamp) <= captured_at)
            .order_by(col(ScreenObservation.timestamp).desc())
            .limit(1)
        )
        representative = result.scalar_one_or_none()
        if representative is None:
            result = await db.execute(
                base_query
                .where(col(ScreenObservation.timestamp) >= captured_at)
                .order_by(col(ScreenObservation.timestamp).asc())
                .limit(1)
            )
            representative = result.scalar_one_or_none()
    if representative is None:
        return None
    details = _observation_details(representative)
    artifacts = _capture_artifacts_from_details(details) or {}
    if Path(str(artifacts.get("screenshot_folder") or "")).expanduser().resolve() != root:
        return None
    if Path(str(artifacts.get("image_path") or "")).expanduser().resolve() == image_path:
        return None
    if artifacts.get("file_format") != metadata.get("file_format"):
        return None
    if artifacts.get("width") != metadata.get("width") or artifacts.get("height") != metadata.get("height"):
        return None
    representative_fingerprint = str(artifacts.get("visual_fingerprint") or "").strip()
    if not representative_fingerprint:
        return None
    run = _visual_run_from_details(details)
    last_seen = _parse_status_recorded_at(run.get("last_seen")) if run else None
    if last_seen is not None:
        distance_from_run = abs((captured_at - last_seen).total_seconds())
        if distance_from_run > _VISUAL_DEDUPE_REFRESH_AFTER.total_seconds():
            return None
    if _fingerprint_distance(visual_fingerprint, representative_fingerprint) > _VISUAL_DUPLICATE_MAX_DISTANCE:
        return None
    return representative


async def _extend_visual_run(
    representative: ScreenObservation,
    *,
    suppressed_path: Path,
    suppressed_at: datetime,
    reason: str,
) -> None:
    details = _observation_details(representative)
    run = _visual_run_from_details(details) or {}
    representative_path = str(run.get("representative_path") or "")
    if not representative_path:
        artifacts = _capture_artifacts_from_details(details) or {}
        representative_path = str(artifacts.get("image_path") or representative.window_title or "")
    first_seen = _min_iso_timestamp(run.get("first_seen"), suppressed_at)
    last_seen = _max_iso_timestamp(run.get("last_seen"), suppressed_at)
    try:
        suppressed_count = int(run.get("suppressed_count") or 0) + 1
    except (TypeError, ValueError):
        suppressed_count = 1
    reasons = run.get("suppressed_reasons")
    reason_counts = dict(reasons) if isinstance(reasons, dict) else {}
    reason_counts[reason] = int(reason_counts.get(reason) or 0) + 1
    next_run = {
        "schema_version": _VISUAL_DEDUPE_VERSION,
        "representative_path": representative_path,
        "first_seen": first_seen,
        "last_seen": last_seen,
        "suppressed_count": suppressed_count,
        "latest_suppressed_path": str(suppressed_path),
        "suppressed_reasons": reason_counts,
    }
    next_details = [
        item for item in details if not item.startswith(SCREENSHOT_VISUAL_RUN_PREFIX)
    ]
    next_details.append(
        SCREENSHOT_VISUAL_RUN_PREFIX + json.dumps(next_run, sort_keys=True, separators=(",", ":"))
    )
    duration_s = _duration_seconds(first_seen, last_seen)
    async with get_session() as db:
        await db.execute(
            update(ScreenObservation)
            .where(ScreenObservation.id == representative.id)
            .values(details_json=json.dumps(next_details), duration_s=duration_s)
        )


def _observation_details(observation: ScreenObservation) -> list[str]:
    try:
        payload = json.loads(observation.details_json or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, list):
        return []
    return [str(item) for item in payload if isinstance(item, str)]


def _capture_artifacts_from_details(details: list[str]) -> dict[str, object] | None:
    for item in details:
        if not item.startswith("capture_artifacts:"):
            continue
        try:
            payload = json.loads(item.removeprefix("capture_artifacts:"))
        except json.JSONDecodeError:
            return None
        if isinstance(payload, dict) and payload.get("provider") == SCREENSHOT_FOLDER_PROVIDER:
            return payload
    return None


def _visual_run_from_details(details: list[str]) -> dict[str, object] | None:
    for item in details:
        if not item.startswith(SCREENSHOT_VISUAL_RUN_PREFIX):
            continue
        try:
            payload = json.loads(item.removeprefix(SCREENSHOT_VISUAL_RUN_PREFIX))
        except json.JSONDecodeError:
            return None
        if isinstance(payload, dict):
            return payload
    return None


def _visual_fingerprint(path: Path) -> str | None:
    try:
        from PIL import Image

        with Image.open(path) as image:
            grayscale = image.convert("L").resize(
                (_VISUAL_FINGERPRINT_SIZE, _VISUAL_FINGERPRINT_SIZE),
                Image.Resampling.BILINEAR,
            )
            if hasattr(grayscale, "get_flattened_data"):
                values = list(grayscale.get_flattened_data())
            else:
                values = list(grayscale.getdata())
    except Exception:
        return None
    if not values:
        return None
    average = sum(int(value) for value in values) / len(values)
    bits = "".join("1" if int(value) >= average else "0" for value in values)
    return f"{int(round(average)):02x}:{int(bits, 2):016x}"


def _fingerprint_distance(left: str, right: str) -> int:
    try:
        left_average, left_bits = left.split(":", 1)
        right_average, right_bits = right.split(":", 1)
        if abs(int(left_average, 16) - int(right_average, 16)) > 4:
            return 65
        return (int(left_bits, 16) ^ int(right_bits, 16)).bit_count()
    except (ValueError, AttributeError):
        return 65


def _min_iso_timestamp(current: object, candidate: datetime) -> str:
    parsed = _parse_status_recorded_at(current)
    if parsed is None or candidate < parsed:
        return candidate.isoformat()
    return parsed.isoformat()


def _max_iso_timestamp(current: object, candidate: datetime) -> str:
    parsed = _parse_status_recorded_at(current)
    if parsed is None or candidate > parsed:
        return candidate.isoformat()
    return parsed.isoformat()


def _duration_seconds(first_seen: str, last_seen: str) -> int:
    first = _parse_status_recorded_at(first_seen)
    last = _parse_status_recorded_at(last_seen)
    if first is None or last is None:
        return 0
    return max(int((last - first).total_seconds()), 0)


def _analysis_candidate_ready(details: list[str], *, now: datetime | None = None) -> bool:
    status = semantic_analysis_status_from_details(details) or {}
    state = str(status.get("status") or "").strip().lower()
    if state in {"", "pending", "needs_reanalysis"}:
        return True
    if state != "failed":
        return False
    try:
        attempts = int(status.get("attempts") or 1)
    except (TypeError, ValueError):
        attempts = 1
    if attempts >= _MAX_ANALYSIS_ATTEMPTS:
        return False
    recorded_at = _parse_status_recorded_at(status.get("recorded_at"))
    if recorded_at is None:
        return True
    return (now or datetime.now(timezone.utc)) - recorded_at >= _FAILED_ANALYSIS_RETRY_AFTER


def _pending_or_reanalysis_status_filter():
    details = col(ScreenObservation.details_json)
    return or_(
        details.contains('"status":"pending"'),
        details.contains('"status": "pending"'),
        details.contains('\\"status\\":\\"pending\\"'),
        details.contains('\\"status\\": \\"pending\\"'),
        details.contains('"status":"needs_reanalysis"'),
        details.contains('"status": "needs_reanalysis"'),
        details.contains('\\"status\\":\\"needs_reanalysis\\"'),
        details.contains('\\"status\\": \\"needs_reanalysis\\"'),
    )


def _retryable_failed_status_filter():
    details = col(ScreenObservation.details_json)
    failed_status = or_(
        details.contains('"status":"failed"'),
        details.contains('"status": "failed"'),
        details.contains('\\"status\\":\\"failed\\"'),
        details.contains('\\"status\\": \\"failed\\"'),
    )
    attempts_clauses = [
        not_(
            or_(
                details.contains('"attempts":'),
                details.contains('\\"attempts\\":'),
            )
        )
    ]
    for attempt in range(_MAX_ANALYSIS_ATTEMPTS):
        attempts_clauses.extend(
            [
                details.contains(f'"attempts":{attempt},'),
                details.contains(f'"attempts":{attempt}}}'),
                details.contains(f'"attempts": {attempt},'),
                details.contains(f'"attempts": {attempt}}}'),
                details.contains(f'\\"attempts\\":{attempt},'),
                details.contains(f'\\"attempts\\":{attempt}}}'),
                details.contains(f'\\"attempts\\": {attempt},'),
                details.contains(f'\\"attempts\\": {attempt}}}'),
            ]
        )
    return and_(failed_status, or_(*attempts_clauses))


def _analysis_candidate_status_filter():
    return or_(
        _pending_or_reanalysis_status_filter(),
        _retryable_failed_status_filter(),
    )


def _parse_status_recorded_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _replace_analysis_details(
    details: list[str],
    *,
    analysis,
    error_reason: str | None,
    status: str = "failed",
) -> list[str]:
    previous_status = semantic_analysis_status_from_details(details) or {}
    try:
        previous_attempts = int(previous_status.get("attempts") or 0)
    except (TypeError, ValueError):
        previous_attempts = 0
    attempts = previous_attempts + 1
    next_details = [
        item
        for item in details
        if not (
            item.startswith("screenshot_analysis:")
            or item.startswith("screenshot_analysis_error:")
            or item.startswith("screenshot_analysis_status:")
        )
    ]
    if analysis is not None:
        next_details.append(screenshot_analysis_detail(analysis))
        next_details.append(screenshot_analysis_status_detail("succeeded"))
    else:
        reason = error_reason or "unknown"
        next_details.append(screenshot_analysis_error_detail(reason))
        next_details.append(screenshot_analysis_status_detail(status, reason=reason, attempts=attempts))
    return next_details


async def _mark_pending_observations_blocked(*, reason: str) -> int:
    """Close every pending visual observation when the route is unavailable."""
    candidates = await _select_analysis_candidates_with_retry(limit=None)
    blocked = 0
    for observation in candidates:
        details = _observation_details(observation)
        if not _analysis_candidate_ready(details):
            continue
        next_details = _replace_analysis_details(
            details,
            analysis=None,
            error_reason=reason,
            status="blocked",
        )
        await _persist_analysis_details_with_retry(observation.id, next_details)
        blocked += 1
    return blocked


def _delete_screenshot_file_safely(image_path: Path, *, root: Path) -> tuple[bool, str | None]:
    """Unlink one regular image file inside ``root``, refusing symlinks and escapes."""
    resolved_root = root.expanduser().resolve()
    try:
        validate_screenshot_folder_root(resolved_root)
    except ScreenshotFolderImageError:
        return False, "invalid_root"
    candidate_raw = image_path.expanduser()
    rel: Path | None = None
    for base in (root.expanduser(), resolved_root):
        try:
            rel = candidate_raw.relative_to(base)
            break
        except ValueError:
            continue
    if rel is None:
        if candidate_raw.is_symlink() or candidate_raw.parent.is_symlink():
            return False, "symlink_refused"
        resolved_parent = candidate_raw.parent.resolve()
        if not resolved_parent.is_relative_to(resolved_root):
            return False, "outside_screenshot_folder"
        rel = (resolved_parent / candidate_raw.name).relative_to(resolved_root)
    if not rel.parts or any(part in {"", ".", ".."} for part in rel.parts):
        return False, "outside_screenshot_folder"

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    opened_fds: list[int] = []
    try:
        cur_fd = os.open(resolved_root, dir_flags)
        opened_fds.append(cur_fd)
        for segment in rel.parts[:-1]:
            cur_fd = os.open(segment, dir_flags, dir_fd=cur_fd)
            opened_fds.append(cur_fd)
        filename = rel.parts[-1]
        info = os.stat(filename, dir_fd=cur_fd, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            return False, "symlink_refused"
        if not stat.S_ISREG(info.st_mode):
            return False, "not_regular_file"
        os.unlink(filename, dir_fd=cur_fd)
        if len(opened_fds) >= 3 and rel.parts[0] == LOCAL_CAPTURE_UPLOAD_DIRNAME:
            try:
                os.rmdir(rel.parts[-2], dir_fd=opened_fds[-2])
            except OSError:
                pass
        return True, None
    except FileNotFoundError:
        return True, None
    except OSError as exc:
        if getattr(exc, "errno", None) in {errno.ELOOP, errno.ENOTDIR}:
            return False, "symlink_refused"
        return False, "unlink_failed"
    finally:
        for fd in reversed(opened_fds):
            try:
                os.close(fd)
            except OSError:
                pass


def _record_image_deletion_details(
    details: list[str],
    *,
    deleted: bool,
    delete_error: str | None,
) -> list[str]:
    next_details: list[str] = []
    updated = False
    for item in details:
        if not updated and item.startswith("capture_artifacts:"):
            try:
                payload = json.loads(item.removeprefix("capture_artifacts:"))
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict) and payload.get("provider") == SCREENSHOT_FOLDER_PROVIDER:
                payload["image_deleted"] = deleted
                if deleted:
                    payload["image_deleted_at"] = datetime.now(timezone.utc).isoformat()
                    payload.pop("image_delete_error", None)
                elif delete_error:
                    payload["image_delete_error"] = delete_error
                next_details.append(
                    "capture_artifacts:" + json.dumps(payload, sort_keys=True, separators=(",", ":"))
                )
                updated = True
                continue
        next_details.append(item)
    return next_details


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

"""Settings API — runtime mode management."""

import asyncio
import contextlib
import json
import logging
import os
import stat
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal, Mapping

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, update
from sqlmodel import col, select

from config.settings import RepoSandboxSettings, settings
from src.db.engine import get_session as get_db
from src.db.models import MemoryEpisode, ScreenObservation, UserProfile
from src.utils.clock import get_clock
from src.runtime_plugins.profiles import (END_OF_DAY_REPORT_ROW, SCREENSHOT_FOLDER_INGEST_ROW, end_of_day_report_enabled,
                                          screenshot_folder_ingest_enabled)
from src.local_runtime_profile_verifier import (
    PROFILE_VERIFIER_VERSION,
    latest_local_runtime_profile_proof,
    local_runtime_profile_receipt_dir,
)
from src.local_runtime_profiles import local_runtime_profile_statuses
from src.model_fabric.configuration import effective_workload_policy
from src.security.trust_contract import EgressClass
from src.vlm_runtime import (
    deferred_vlm_live_probe,
    effective_vlm_base_url,
    effective_vlm_chat_api_base,
    effective_vlm_status,
)
from src.execution.repo_sandbox import (
    RepoSandboxError,
    RepoSandboxLimits,
    RootlessDockerRepoSandbox,
    build_repo_repair_executor,
    executor_posture_digest,
    _repo_sandbox_settings_path as _shared_repo_sandbox_settings_path,
    limits_digest,
    load_persisted_repo_sandbox_settings,
    persist_repo_sandbox_settings,
)
from src.observer.insight_queue import insight_queue
from src.observer.manager import context_manager
from src.observer.screen_analysis_settings import (
    SCREENSHOT_FOLDER_ENV,
    effective_screen_analysis_model,
    effective_screen_analysis_provider,
    normalize_openrouter_model_identifier,
    read_screen_analysis_settings,
    screen_analysis_settings_path,
    write_screen_analysis_settings,
)
from src.observer.screenshot_semantic_analysis import semantic_analysis_status_from_details
from src.observer.user_state import InterruptionMode
from src.tools.policy import MCP_POLICY_MODES, TOOL_POLICY_MODES
from src.scheduler.background_inference import (
    BACKGROUND_INFERENCE_JOBS,
    SETTINGS_UNREADABLE,
    BackgroundInferenceSettingsUnreadable,
    background_inference_job_enabled,
    background_inference_status,
    write_background_inference_settings,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class AgentNetworkAllowListRequest(BaseModel):
    """The operator's full allow-list for agent commands' private network (#1130 slice 3)."""

    model_config = ConfigDict(extra="forbid")

    entries: list[dict] = Field(max_length=64)


class InterruptionModeRequest(BaseModel):
    mode: str


class BackgroundInferenceSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jobs: dict[str, StrictBool] = Field(min_length=1, max_length=len(BACKGROUND_INFERENCE_JOBS))
    # Required (with every job listed) to overwrite an unreadable toggle file.
    replace_unreadable: StrictBool = False


class ScreenAnalysisSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    provider: str | None = None
    model: str | None = None
    # The legacy capture fields (LEGACY_CAPTURE_SETTINGS_FIELDS) are not
    # accepted here (#664): Seraph reads local image files and does not own
    # capture cadence or preservation. ``extra="forbid"`` rejects them.
    screenshot_folder: str | None = None
    archive_retention_days: int | None = None
    archive_max_mb: int | None = None


class ManualReportRequest(BaseModel):
    send_email: bool = False
    preview_acknowledged: bool = False
    report_date: date | None = None


class ScreenshotFolderPickResponse(BaseModel):
    screenshot_folder: str
    screenshot_folder_source: str


class ToolPolicyModeRequest(BaseModel):
    mode: str


class ApprovalModeRequest(BaseModel):
    mode: str


class McpPolicyModeRequest(BaseModel):
    mode: str


class RepoSandboxSettingsRequest(BaseModel):
    """Bounded operator settings for the fixed repository worker profile."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    executor_kind: Literal["local", "docker_rootless", "docker_rootful"] | None = None
    docker_socket: str | None = None
    worker_image_digest: str | None = None
    profile: str | None = None
    node_runtime_path: str | None = None
    require_isolation: bool | None = None


# Active screenshot semantic analysis is OpenRouter-only. Retained settings
# from the historical local/Apple routes are normalized away by the reader.
_VALID_SCREEN_ANALYSIS_PROVIDERS = frozenset({"", "openrouter", "near_tee", "own_server"})
_VALID_TOOL_POLICY_MODES = set(TOOL_POLICY_MODES)
_VALID_MCP_POLICY_MODES = set(MCP_POLICY_MODES)
_VALID_APPROVAL_MODES = {"off", "high_risk"}
_SCREENSHOT_FOLDER_ENV = SCREENSHOT_FOLDER_ENV
_SCREENSHOT_DIGEST_TOOL_NAME = "screenshot_observation_digest"
_SCREENSHOT_STALE_STATUSES = {"source_missing", "stale_root"}
_SCREENSHOT_FOLDER_SUMMARY_TIMEOUT_S = 0.25
_SCREENSHOT_PIPELINE_SUMMARY_TIMEOUT_S = 0.25
_REPORT_RECEIPT_SUMMARY_TIMEOUT_S = 0.25
_LOCAL_RUNTIME_PROOF_SUMMARY_TIMEOUT_S = 0.25


def _repo_sandbox_settings_path() -> Path:
    return _shared_repo_sandbox_settings_path()


def _load_persisted_repo_sandbox_settings() -> tuple[RepoSandboxSettings, str | None]:
    return load_persisted_repo_sandbox_settings()


def _persist_repo_sandbox_settings(value: RepoSandboxSettings) -> None:
    persist_repo_sandbox_settings(value)


def _executor_posture_projection(
    value: RepoSandboxSettings,
    receipt: Mapping[str, object],
    *,
    executor_kind: str,
    limits_digest_value: str | None,
) -> tuple[dict[str, object], dict[str, object]]:
    """Build complete display posture without rewriting the reviewed receipt.

    Docker preflight can be blocked before it has evidence for isolation,
    network, or resource enforcement.  The settings DTO still needs typed
    display fields for the operator UI, so fill only missing fields with
    bounded ``unverified`` labels.  Keep the exact server posture and digest
    alongside the normalized copy for audit and approval traceability.
    """

    raw_value = receipt.get("posture")
    raw_posture = dict(raw_value) if isinstance(raw_value, Mapping) else {}
    preparation_ready = receipt.get("ok") is True
    default_isolation = (
        "none"
        if executor_kind == "local"
        else (
            "rootless_container"
            if executor_kind == "docker_rootless"
            else "rootful_container"
        )
        if preparation_ready
        else "unverified"
    )
    default_network = (
        "not_verified"
        if executor_kind == "local"
        else "none" if preparation_ready else "unverified"
    )
    default_resources = (
        "admission_and_wall_timeout_only"
        if executor_kind == "local"
        else "verified_fixed_limits" if preparation_ready else "unverified"
    )

    def present(key: str, default: object, *sources: Mapping[str, object]) -> object:
        for source in sources:
            if key in source:
                return source[key]
        return default

    raw_isolation = present(
        "isolation_claim",
        receipt.get("isolation_claim", default_isolation),
        raw_posture,
    )
    raw_network = present(
        "network_isolation",
        "none" if raw_posture.get("network") == "none" else receipt.get("network_isolation", default_network),
        raw_posture,
    )
    raw_resources = present(
        "resource_enforcement",
        "verified_fixed_limits"
        if raw_posture.get("resource_controllers") == "verified"
        else receipt.get("resource_enforcement", default_resources),
        raw_posture,
    )
    # A blocked Docker receipt cannot retain a positive capability claim from
    # an incomplete or stale posture payload.
    if executor_kind != "local" and not preparation_ready:
        raw_isolation = raw_network = raw_resources = "unverified"

    posture = dict(raw_posture)
    posture.update(
        {
            "kind": executor_kind,
            "profile": str(
                present(
                    "profile",
                    receipt.get("profile") or value.profile or "repo-python-pytest-v1",
                    raw_posture,
                )
            ),
            "isolation_claim": raw_isolation if isinstance(raw_isolation, str) else default_isolation,
            "network_isolation": raw_network if isinstance(raw_network, str) else default_network,
            "resource_enforcement": raw_resources if isinstance(raw_resources, str) else default_resources,
            "image_digest": present("image_digest", receipt.get("image_digest"), raw_posture),
            "limits_digest": present("limits_digest", limits_digest_value, raw_posture),
            "local_host_execution_required": (
                present(
                    "local_host_execution_required",
                    executor_kind == "local",
                    raw_posture,
                )
                if isinstance(
                    present("local_host_execution_required", None, raw_posture),
                    bool,
                )
                else executor_kind == "local"
            ),
        }
    )
    if executor_kind == "local" and posture.get("image_digest") == "":
        # Empty local image metadata is display absence. Raw approval posture
        # and its authority digest keep the original server receipt unchanged.
        posture["image_digest"] = None
    return posture, raw_posture


def _repo_sandbox_settings_payload(
    value: RepoSandboxSettings,
    *,
    configuration_error: str | None = None,
) -> dict[str, object]:
    try:
        limits = RepoSandboxLimits.from_settings(value)
        limits_payload = {
            field_name: getattr(limits, field_name)
            for field_name in limits.__dataclass_fields__
        }
        digest = limits_digest(limits)
    except (TypeError, ValueError) as exc:
        limits_payload = {}
        digest = None
        limit_error = str(exc)
    else:
        limit_error = None
    # The executor worker owns the concrete preflight implementations.  Keep
    # this API projection compatible with both the pre-M4 rootless class and
    # the additive executor selector until the worker publishes its factory.
    executor_kind = str(getattr(value, "executor_kind", "local") or "local")
    if executor_kind not in {"local", "docker_rootless", "docker_rootful"}:
        executor_kind = "local"
    try:
        executor = build_repo_repair_executor(value)
        preflight = executor.preflight()
        receipt = preflight.as_receipt()
    except (TypeError, ValueError, OSError, RepoSandboxError) as exc:
        receipt = {
            "profile": str(value.profile),
            "executor_kind": executor_kind,
            "status": "blocked",
            "ok": False,
            "reason": "settings_invalid",
            "operator_visible": True,
            "detail": type(exc).__name__,
        }
    # ``engineering.repo-change.v1`` is the historical strict rootless
    # capability.  Keep its probe visible as a separate receipt, but never
    # contact Docker merely because the newly selected local executor is
    # displayed in settings.
    if executor_kind == "local":
        legacy_repo_change_preflight = {
            "profile": "repo-python-pytest-v1",
            "executor_kind": "docker_rootless",
            "status": "not_selected",
            "ok": False,
            "reason": "legacy_repo_change_rootless_not_selected",
            "operator_visible": True,
            "posture": {
                "kind": "docker_rootless",
                "profile": "repo-python-pytest-v1",
                "isolation_claim": "rootless_container",
                "network_isolation": "not_verified",
                "resource_enforcement": "not_verified",
            },
        }
    else:
        try:
            legacy_config = value.model_copy(update={"executor_kind": "docker_rootless"})
            legacy_repo_change_preflight = RootlessDockerRepoSandbox(config=legacy_config).preflight().as_receipt()
        except (TypeError, ValueError, OSError, RepoSandboxError) as exc:
            legacy_repo_change_preflight = {
                "profile": "repo-python-pytest-v1",
                "executor_kind": "docker_rootless",
                "status": "blocked",
                "ok": False,
                "reason": "legacy_repo_change_preflight_failed",
                "operator_visible": True,
                "detail": type(exc).__name__,
            }
    if executor_kind == "local" and not bool(value.enabled):
        # Local execution is deliberately a trusted-host posture.  Preserve
        # the executor's server-built posture and digest while making the
        # disabled state explicit; the settings endpoint cannot mint the
        # per-job local_host_execution permission required at dispatch.
        receipt = {
            **receipt,
            "status": "blocked",
            "ok": False,
            "reason": str(receipt.get("reason") or "repo_sandbox_disabled"),
            "operator_visible": True,
        }
    if configuration_error:
        receipt = {
            **receipt,
            "status": "blocked",
            "ok": False,
            "reason": configuration_error,
            "operator_visible": True,
        }
    posture, raw_posture = _executor_posture_projection(
        value,
        receipt,
        executor_kind=executor_kind,
        limits_digest_value=digest,
    )
    # The digest is the executor's raw server receipt, never the UI-complete
    # projection.  Keep the basis explicit so a consumer cannot compare a
    # display-only defaulted posture against an approval digest by accident.
    posture_digest = str(
        receipt.get("posture_digest") or executor_posture_digest(raw_posture)
    )
    preparation_ready = bool(receipt.get("ok") is True)
    execution_ready = preparation_ready and executor_kind != "local"
    if configuration_error:
        status = "blocked"
        status_reason = configuration_error
    elif not preparation_ready:
        status = "blocked"
        status_reason = str(receipt.get("reason") or "executor_preparation_blocked")
    elif executor_kind == "local":
        # Local preparation is usable on a CPU host, but settings cannot mint
        # the per-job host permission.  Keep this top-level state blocked so
        # a strict UI never mistakes preparation for execution authorization.
        status = "blocked"
        status_reason = "local_host_approval_required"
    else:
        status = "ready"
        status_reason = None
    return {
        "enabled": bool(value.enabled),
        "executor_kind": executor_kind,
        "executor_profile": f"{executor_kind}:{value.profile}",
        "executor_posture": posture,
        "executor_posture_raw": raw_posture,
        "executor_posture_digest": posture_digest,
        "executor_posture_digest_basis": "executor_posture_raw",
        "local_host_approval_required": executor_kind == "local",
        "docker_socket": value.docker_socket,
        "worker_image_digest": value.worker_image_digest,
        "profile": value.profile,
        "node_runtime_path": value.node_runtime_path,
        "require_isolation": bool(getattr(value, "require_isolation", False)),
        "limits": limits_payload,
        "limits_digest": digest,
        "limits_editable": False,
        "preflight": receipt,
        "legacy_repo_change_preflight": legacy_repo_change_preflight,
        "preparation_ready": preparation_ready,
        # A settings document can never contain a job-bound local permission;
        # callers must obtain the exact approval during repair preparation.
        "execution_ready": execution_ready,
        "settings_path": str(_repo_sandbox_settings_path()),
        "status": status,
        "status_reason": status_reason,
        "reason": status_reason,
        "configuration_error": configuration_error or limit_error,
        "operator_visible": True,
    }


def _screen_archive_dir() -> tuple[Path, str]:
    seraph_configured = os.environ.get("SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR", "").strip()
    if seraph_configured:
        return Path(seraph_configured).expanduser().resolve(), "SERAPH_SCREEN_CAPTURE_ARCHIVE_DIR"
    settings_configured = settings.screen_capture_archive_dir.strip()
    if settings_configured:
        return Path(settings_configured).expanduser().resolve(), "SCREEN_CAPTURE_ARCHIVE_DIR"
    return (
        Path("~/Library/Application Support/Seraph/artifacts/screen-captures").expanduser().resolve(),
        "default",
    )


def _screenshot_folder() -> tuple[Path, str]:
    configured = os.environ.get(_SCREENSHOT_FOLDER_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve(), _SCREENSHOT_FOLDER_ENV
    payload = _read_screen_analysis_settings()
    settings_configured = str(payload.get("screenshot_folder") or "").strip()
    if settings_configured:
        return Path(settings_configured).expanduser().resolve(), "screen-analysis-settings"
    return Path(settings.workspace_dir).expanduser().resolve() / "artifacts" / "screenshot-folder", "default"


def _report_archive_dir() -> tuple[Path, str]:
    configured = settings.report_archive_dir.strip()
    if configured:
        return Path(configured).expanduser().resolve(), "REPORT_ARCHIVE_DIR"
    return Path(settings.workspace_dir).expanduser().resolve() / "artifacts" / "reports", "default"


def _screen_analysis_settings_path() -> Path:
    return screen_analysis_settings_path()


def _daemon_status_file_path() -> Path:
    configured = os.environ.get("SERAPH_DAEMON_STATUS_FILE", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(settings.workspace_dir).expanduser().resolve() / "daemon-status.json"


def _read_daemon_status(max_age_seconds: float = 45) -> dict[str, object]:
    path = _daemon_status_file_path()
    status: dict[str, object] = {
        "state": "unknown",
        "screen_analysis": "unknown",
        "capture_ready": False,
        "alive": False,
        "last_error": None,
        "last_error_kind": None,
        "updated_at": None,
        "status_source": "daemon-status-file",
    }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return status
    if not isinstance(payload, dict):
        return status
    for key in (
        "state",
        "screen_analysis",
        "last_error",
        "last_error_kind",
        "updated_at",
        "active_window",
        "frontmost_app",
        "window_title",
        "last_poll_at",
        "last_capture_at",
        "last_context_post_at",
    ):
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
            status["alive"] = (get_clock().now(timezone.utc) - parsed).total_seconds() < max_age_seconds
        except ValueError:
            status["alive"] = False
    return status


def _read_screen_analysis_settings() -> dict[str, object]:
    return read_screen_analysis_settings()


def _strip_derived_screen_fields(payload: dict[str, object], *, explicit_provider: bool = False) -> None:
    """Drop read-time projections before persisting. Only the operator's
    provider choice is stored; the NEAR TEE model is canonical model-fabric
    state and is never persisted here."""
    selected = payload.pop("provider_selected", None)
    for derived in ("provider_blocked_reason", "daemon_cloud_provider", "daemon_capture_handoff",
            "near_tee_vision_available", "own_server_vision_available", "settings_unreadable",
            "deprecated_compatibility_fields"):
        payload.pop(derived, None)
    if payload.get("provider") in {"", None} and selected in {"near_tee", "own_server"} and not explicit_provider:
        # Keep the operator's vision-slot choice across a temporarily unavailable slot.
        payload["provider"] = selected
    if payload.get("provider") in {"near_tee", "own_server"}:
        payload["model"] = ""


def _write_screen_analysis_settings(payload: dict[str, object]) -> None:
    write_screen_analysis_settings(payload)


def _is_local_request(request: Request) -> bool:
    client_host = request.client.host if request.client is not None else ""
    return client_host in {"127.0.0.1", "::1", "localhost", "testclient"}


async def _choose_screenshot_folder_with_native_dialog() -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            "osascript",
            "-e",
            'POSIX path of (choose folder with prompt "Choose Seraph screenshot folder")',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Native folder picker is unavailable") from exc
    try:
        stdout, stderr = await get_clock().wait_for(process.communicate(), timeout=90)
    except asyncio.TimeoutError as exc:
        process.kill()
        await process.communicate()
        raise HTTPException(status_code=504, detail="Native folder picker timed out") from exc
    if process.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip() or "Native folder picker was cancelled"
        raise HTTPException(status_code=400, detail=detail)
    selected = stdout.decode("utf-8", errors="replace").strip()
    if not selected:
        raise HTTPException(status_code=400, detail="Native folder picker returned no folder")
    return selected


def _normalize_screenshot_folder_for_save(configured_root: str) -> str:
    candidate = Path(configured_root).expanduser()
    if str(candidate) and not candidate.is_absolute():
        raise HTTPException(status_code=422, detail="screenshot_folder must be an absolute path")
    if ".." in candidate.parts:
        raise HTTPException(status_code=422, detail="screenshot_folder must not contain '..' path traversal components")
    normalized = candidate.resolve()
    from src.observer.screenshot_folder_source import ScreenshotFolderImageError, validate_screenshot_folder_root

    try:
        validate_screenshot_folder_root(normalized)
    except ScreenshotFolderImageError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return str(normalized)


def _screen_artifact_summary(archive_dir: Path) -> dict[str, object]:
    if not archive_dir.exists():
        return {"artifact_count": 0, "last_artifact_at": None}
    try:
        image_mtimes = []
        for path in archive_dir.rglob("*.png"):
            if not path.is_file():
                continue
            try:
                image_mtimes.append(path.stat().st_mtime)
            except OSError as exc:
                logger.warning("Screen artifact stat skipped: %s", exc)
    except OSError as exc:
        logger.warning("Screen artifact filesystem summary failed: %s", exc)
        return {"artifact_count": 0, "last_artifact_at": None}
    if not image_mtimes:
        return {"artifact_count": 0, "last_artifact_at": None}
    latest_mtime = max(image_mtimes)
    return {
        "artifact_count": len(image_mtimes),
        "last_artifact_at": datetime.fromtimestamp(latest_mtime, timezone.utc).isoformat(),
    }


def _screenshot_folder_summary(root: Path) -> dict[str, object]:
    from src.observer.screenshot_folder_source import (
        LOCAL_CAPTURE_UPLOAD_DIRNAME,
        SUPPORTED_IMAGE_EXTENSIONS,
        _capture_timestamp,
    )

    resolved_root = root.resolve()
    capture_store_root = root / LOCAL_CAPTURE_UPLOAD_DIRNAME
    if not root.exists():
        return {
            "status": "not_found",
            "image_count": 0,
            "last_image_at": None,
            "last_image_at_source": None,
            "exists": False,
            "readable": False,
            "capture_store_bytes": 0,
            "capture_store_file_count": 0,
        }
    if not root.is_dir():
        return {
            "status": "invalid_root",
            "image_count": 0,
            "last_image_at": None,
            "last_image_at_source": None,
            "exists": True,
            "readable": False,
            "capture_store_bytes": None,
            "capture_store_file_count": None,
        }
    image_count = 0
    latest_captured_at: datetime | None = None
    latest_captured_at_source: str | None = None
    capture_store_bytes = 0
    capture_store_file_count = 0
    try:
        for path in root.rglob("*"):
            if path.is_file() and path.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS:
                image_count += 1
                if path.is_relative_to(capture_store_root) and not path.is_symlink():
                    # Same walk: the private daemon upload store's usage.
                    with contextlib.suppress(FileNotFoundError):
                        capture_store_bytes += path.lstat().st_size
                        capture_store_file_count += 1
                captured_at, captured_at_source = _capture_timestamp(path, resolved_root)
                if latest_captured_at is None or captured_at > latest_captured_at:
                    latest_captured_at = captured_at
                    latest_captured_at_source = captured_at_source
    except OSError as exc:
        logger.warning("Screenshot folder source summary failed: %s", exc)
        return {
            "status": "read_error",
            "image_count": 0,
            "last_image_at": None,
            "last_image_at_source": None,
            "exists": True,
            "readable": False,
            "capture_store_bytes": None,
            "capture_store_file_count": None,
        }
    return {
        "status": "ready" if image_count else "empty",
        "image_count": image_count,
        "last_image_at": latest_captured_at.isoformat() if latest_captured_at is not None else None,
        "last_image_at_source": latest_captured_at_source,
        "exists": True,
        "readable": True,
        "summary_status": "ready",
        "summary_failure": None,
        "capture_store_bytes": capture_store_bytes,
        "capture_store_file_count": capture_store_file_count,
    }


def _fallback_screenshot_folder_summary(root: Path, *, status: str) -> dict[str, object]:
    exists = root.exists()
    readable = root.is_dir() and os.access(root, os.R_OK)
    return {
        "status": status,
        "image_count": 0,
        "last_image_at": None,
        "last_image_at_source": None,
        "exists": exists,
        "readable": readable,
        "summary_status": "partial",
        "summary_failure": status,
        "capture_store_bytes": None,
        "capture_store_file_count": None,
    }


async def _screenshot_folder_summary_fast(root: Path) -> dict[str, object]:
    try:
        return await get_clock().wait_for(
            asyncio.to_thread(_screenshot_folder_summary, root),
            timeout=_SCREENSHOT_FOLDER_SUMMARY_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        logger.warning("Screenshot folder filesystem summary timed out: %s", root)
        return _fallback_screenshot_folder_summary(root, status="summary_timeout")
    except OSError as exc:
        logger.warning("Screenshot folder filesystem summary failed: %s", exc)
        return _fallback_screenshot_folder_summary(root, status="read_error")


def _screen_observation_details(details_json: str | None) -> list[object]:
    try:
        payload = json.loads(details_json or "[]")
    except json.JSONDecodeError:
        return []
    return payload if isinstance(payload, list) else []


def _utc_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _is_screenshot_folder_observation(observation: ScreenObservation) -> bool:
    if observation.app_name == "Screenshot Folder":
        return True
    for item in _screen_observation_details(observation.details_json):
        if not (isinstance(item, str) and item.startswith("capture_artifacts:")):
            continue
        try:
            artifacts = json.loads(item.removeprefix("capture_artifacts:"))
        except json.JSONDecodeError:
            continue
        if isinstance(artifacts, dict) and artifacts.get("provider") == "screenshot_folder":
            return True
    return False


def _screenshot_capture_artifacts(details: list[object]) -> dict[str, object] | None:
    for item in details:
        if not (isinstance(item, str) and item.startswith("capture_artifacts:")):
            continue
        try:
            artifacts = json.loads(item.removeprefix("capture_artifacts:"))
        except json.JSONDecodeError:
            continue
        if isinstance(artifacts, dict) and artifacts.get("provider") == "screenshot_folder":
            return artifacts
    return None


def _screenshot_root_matches_current(artifacts: dict[str, object] | None, root: Path | None) -> bool:
    if root is None:
        return True
    if not artifacts:
        return False
    try:
        artifact_root_value = str(artifacts.get("screenshot_folder") or "").strip()
        if artifact_root_value:
            return Path(artifact_root_value).expanduser().resolve() == root
        image_path_value = str(artifacts.get("image_path") or "").strip()
        if not image_path_value:
            return False
        return Path(image_path_value).expanduser().resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def _screenshot_status_from_details(details: list[object]) -> dict[str, object]:
    status = semantic_analysis_status_from_details(details) or {}
    return status if status else {"status": "unknown"}


def _classify_screenshot_observation(
    observation: ScreenObservation,
    *,
    root: Path | None,
) -> tuple[str, dict[str, object], dict[str, object] | None]:
    details = _screen_observation_details(observation.details_json)
    status = _screenshot_status_from_details(details)
    state = str(status.get("status") or "unknown").strip().lower() or "unknown"
    artifacts = _screenshot_capture_artifacts(details)
    if state == "succeeded":
        return "succeeded", status, artifacts
    if state in _SCREENSHOT_STALE_STATUSES:
        return state, status, artifacts
    if artifacts is not None and not _screenshot_root_matches_current(artifacts, root):
        return "stale_root", status, artifacts
    return state, status, artifacts


async def _screenshot_folder_pipeline_summary(root: Path | None = None) -> dict[str, object]:
    from src.observer.screenshot_folder_source import (
        screenshot_folder_persistence_status,
        screenshot_pipeline_filter,
    )

    async with get_db() as db:
        base_filters = [
            col(ScreenObservation.blocked) == False,  # noqa: E712
            screenshot_pipeline_filter(),
        ]

        status_counts: dict[str, int] = {
            "pending": 0,
            "succeeded": 0,
            "failed": 0,
            "blocked": 0,
            "needs_reanalysis": 0,
            "source_missing": 0,
            "stale_root": 0,
            "unknown": 0,
        }
        current_observation_count = 0
        current_latest_observation_at: datetime | None = None
        latest_analyzed_at: str | None = None
        latest_failure: str | None = None
        visual_detail_payloads: list[str] = []
        classification_result = await db.execute(
            select(ScreenObservation)
            .where(*base_filters)
            .order_by(col(ScreenObservation.timestamp).desc())
        )
        observations = list(classification_result.scalars().all())
        total_observations = len(observations)
        for observation in observations:
            state, status, artifacts = _classify_screenshot_observation(observation, root=root)
            status_counts[state if state in status_counts else "unknown"] += 1
            if state in _SCREENSHOT_STALE_STATUSES:
                continue
            visual_detail_payloads.append(str(observation.details_json or ""))
            if _screenshot_root_matches_current(artifacts, root):
                current_observation_count += 1
                if current_latest_observation_at is None:
                    current_latest_observation_at = observation.timestamp
            if state == "succeeded" and latest_analyzed_at is None:
                recorded_at = status.get("recorded_at")
                if isinstance(recorded_at, str):
                    latest_analyzed_at = recorded_at
            if state in {"failed", "blocked"} and latest_failure is None:
                latest_failure = str(status.get("reason") or "analysis failed")

        visual_runs = _screenshot_visual_run_summary(visual_detail_payloads)
        latest_observation_at = _utc_iso(current_latest_observation_at)

        digest_result = await db.execute(
            select(MemoryEpisode)
            .where(col(MemoryEpisode.source_tool_name) == _SCREENSHOT_DIGEST_TOOL_NAME)
            .order_by(col(MemoryEpisode.observed_at).desc())
            .limit(1)
        )
        latest_digest = digest_result.scalar_one_or_none()
        digest_count_result = await db.execute(
            select(func.count())
            .select_from(MemoryEpisode)
            .where(col(MemoryEpisode.source_tool_name) == _SCREENSHOT_DIGEST_TOOL_NAME)
        )
        digest_count = int(digest_count_result.scalar_one() or 0)

    return {
        "observation_count": current_observation_count if root is not None else total_observations,
        "total_observation_count": total_observations,
        "analysis_status": status_counts,
        "analysis_backlog": status_counts["pending"] + status_counts["needs_reanalysis"] + status_counts["unknown"],
        "analysis_failures": status_counts["failed"],
        "analysis_blocked": status_counts["blocked"],
        "stale_count": status_counts["source_missing"] + status_counts["stale_root"],
        "source_missing_count": status_counts["source_missing"],
        "stale_root_count": status_counts["stale_root"],
        "visual_run_count": visual_runs["visual_run_count"],
        "visual_suppressed_count": visual_runs["visual_suppressed_count"],
        "persistence": screenshot_folder_persistence_status(),
        "latest_observation_at": latest_observation_at,
        "latest_analyzed_at": latest_analyzed_at,
        "latest_failure": latest_failure,
        "digest_count": digest_count,
        "latest_digest_at": _utc_iso(latest_digest.observed_at) if latest_digest is not None else None,
        "metadata_status": "ready",
        "metadata_failure": None,
    }


def _empty_screenshot_folder_pipeline_summary(*, latest_failure: str | None = None) -> dict[str, object]:
    from src.observer.screenshot_folder_source import screenshot_folder_persistence_status

    return {
        "observation_count": 0,
        "analysis_status": {
            "pending": 0,
            "succeeded": 0,
            "failed": 0,
            "needs_reanalysis": 0,
            "source_missing": 0,
            "stale_root": 0,
            "unknown": 0,
        },
        "total_observation_count": 0,
        "analysis_backlog": 0,
        "analysis_failures": 0,
        "stale_count": 0,
        "source_missing_count": 0,
        "stale_root_count": 0,
        "visual_run_count": 0,
        "visual_suppressed_count": 0,
        "persistence": screenshot_folder_persistence_status(),
        "latest_observation_at": None,
        "latest_analyzed_at": None,
        "latest_failure": latest_failure,
        "digest_count": 0,
        "latest_digest_at": None,
        "metadata_status": "partial",
        "metadata_failure": latest_failure,
    }


def _screenshot_visual_run_summary(details_payloads: list[str]) -> dict[str, int]:
    visual_run_count = 0
    visual_suppressed_count = 0
    for payload in details_payloads:
        for item in _screen_observation_details(payload):
            if not (isinstance(item, str) and item.startswith("screenshot_visual_run:")):
                continue
            try:
                visual_run = json.loads(item.removeprefix("screenshot_visual_run:"))
            except json.JSONDecodeError:
                continue
            if not isinstance(visual_run, dict):
                continue
            visual_run_count += 1
            try:
                visual_suppressed_count += max(int(visual_run.get("suppressed_count") or 0), 0)
            except (TypeError, ValueError):
                continue
    return {
        "visual_run_count": visual_run_count,
        "visual_suppressed_count": visual_suppressed_count,
    }


async def _screenshot_folder_pipeline_summary_fast(root: Path | None = None) -> dict[str, object]:
    try:
        return await get_clock().wait_for(
            _screenshot_folder_pipeline_summary(root),
            timeout=_SCREENSHOT_PIPELINE_SUMMARY_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        logger.warning("Screenshot folder pipeline summary timed out")
        return _empty_screenshot_folder_pipeline_summary(latest_failure="analysis metadata timed out")
    except Exception as exc:
        logger.warning("Screenshot folder pipeline summary failed: %s", exc)
        return _empty_screenshot_folder_pipeline_summary(latest_failure="analysis metadata unavailable")


def _report_receipt_summary(report_dir: Path) -> dict[str, object]:
    receipts_dir = report_dir / "receipts"
    if not receipts_dir.exists():
        return {"receipt_count": 0, "last_receipt_at": None}
    receipt_mtimes = []
    try:
        for path in receipts_dir.rglob("*.json"):
            if path.is_file():
                receipt_mtimes.append(path.stat().st_mtime)
    except OSError as exc:
        logger.warning("Report receipt filesystem summary failed: %s", exc)
        return {"receipt_count": 0, "last_receipt_at": None}
    if not receipt_mtimes:
        return {"receipt_count": 0, "last_receipt_at": None}
    return {
        "receipt_count": len(receipt_mtimes),
        "last_receipt_at": datetime.fromtimestamp(max(receipt_mtimes), timezone.utc).isoformat(),
    }


async def _report_receipt_summary_fast(report_dir: Path) -> dict[str, object]:
    try:
        return await get_clock().wait_for(
            asyncio.to_thread(_report_receipt_summary, report_dir),
            timeout=_REPORT_RECEIPT_SUMMARY_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        logger.warning("Report receipt filesystem summary timed out: %s", report_dir)
        return {"receipt_count": 0, "last_receipt_at": None}
    except OSError as exc:
        logger.warning("Report receipt filesystem summary failed: %s", exc)
        return {"receipt_count": 0, "last_receipt_at": None}


def _local_runtime_profile_receipt_dir() -> Path:
    return local_runtime_profile_receipt_dir()


def _local_runtime_profile_proof_summary() -> dict[str, object]:
    receipts_dir = _local_runtime_profile_receipt_dir()
    summary: dict[str, object] = {
        "schema_version": PROFILE_VERIFIER_VERSION,
        "receipt_count": 0,
        "last_receipt_at": None,
        "last_receipt_sha256": None,
        "last_receipt_path": None,
        "status": "missing",
        "per_request_reasoning_control": "unverified",
        "safe_for_single_backend_profile_routing": False,
        "notes": [],
    }
    try:
        receipts = sorted((path for path in receipts_dir.glob("*.json") if path.is_file()))
    except OSError as exc:
        logger.warning("Local runtime profile receipt summary failed: %s", exc)
        summary["status"] = "read_error"
        summary["notes"] = ["profile receipt directory could not be read"]
        return summary
    summary["receipt_count"] = len(receipts)
    if not receipts:
        return summary

    proof = latest_local_runtime_profile_proof(
        expected_base_url=effective_vlm_chat_api_base() or effective_vlm_base_url(),
        expected_model=settings.local_model or settings.local_vlm_model or settings.default_model,
    )
    summary.update(
        {
            "last_receipt_at": proof.get("finished_at"),
            "last_receipt_sha256": proof.get("sha256"),
            "last_receipt_path": proof.get("receipt_path"),
            "status": proof.get("status", "unsafe"),
            "per_request_reasoning_control": str(proof.get("per_request_reasoning_control") or "unverified"),
            "safe_for_single_backend_profile_routing": bool(
                proof.get("safe_for_single_backend_profile_routing") is True
            ),
            "notes": proof.get("notes") if isinstance(proof.get("notes"), list) else [],
            "base_url": proof.get("base_url"),
            "model": proof.get("model"),
        }
    )
    return summary


async def _local_runtime_profile_proof_summary_fast() -> dict[str, object]:
    try:
        return await get_clock().wait_for(
            asyncio.to_thread(_local_runtime_profile_proof_summary),
            timeout=_LOCAL_RUNTIME_PROOF_SUMMARY_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        logger.warning("Local runtime profile receipt summary timed out")
        return {
            "schema_version": PROFILE_VERIFIER_VERSION,
            "receipt_count": 0,
            "last_receipt_at": None,
            "last_receipt_sha256": None,
            "last_receipt_path": None,
            "status": "summary_timeout",
            "per_request_reasoning_control": "unverified",
            "safe_for_single_backend_profile_routing": False,
            "notes": ["profile receipt summary timed out"],
        }
    except Exception as exc:
        logger.warning("Local runtime profile receipt summary failed: %s", exc)
        return {
            "schema_version": PROFILE_VERIFIER_VERSION,
            "receipt_count": 0,
            "last_receipt_at": None,
            "last_receipt_sha256": None,
            "last_receipt_path": None,
            "status": "summary_unavailable",
            "per_request_reasoning_control": "unverified",
            "safe_for_single_backend_profile_routing": False,
            "notes": ["profile receipt summary unavailable"],
        }


def _archive_dir_status(path: Path) -> dict[str, object]:
    creation_error = None
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
    except OSError as exc:
        creation_error = str(exc)
    mode_private = False
    if path.exists() and path.is_dir():
        try:
            mode_private = stat.S_IMODE(path.stat().st_mode) == 0o700
        except OSError:
            mode_private = False
    return {
        "exists": path.exists(),
        "writable": path.is_dir() and os.access(path, os.W_OK),
        "private": mode_private,
        "creation_error": creation_error,
    }


@router.get("/settings/interruption-mode")
async def get_interruption_mode():
    """Get current interruption mode, attention budget, and user state."""
    notice = await context_manager.unread_mode_notice("interruption_mode")
    ctx = context_manager.get_context()
    return {
        "mode": ctx.interruption_mode,
        "attention_budget_remaining": ctx.attention_budget_remaining,
        "user_state": ctx.user_state,
        **notice,
    }


@router.put("/settings/interruption-mode")
async def set_interruption_mode(body: InterruptionModeRequest):
    """Update interruption mode. Resets attention budget to mode default."""
    # Validate mode
    valid_modes = {m.value for m in InterruptionMode}
    if body.mode not in valid_modes:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid mode '{body.mode}'. Must be one of: {', '.join(sorted(valid_modes))}",
        )

    focus = InterruptionMode.focus.value
    if context_manager.get_context().interruption_mode == focus and body.mode != focus:
        # Before the mode changes, so no reader expires what focus held back.
        await insight_queue.restart_expiry()

    elif body.mode == focus:
        with contextlib.suppress(Exception):  # never a reason to refuse quiet
            await insight_queue.peek_all()  # drops what has already expired, so focus does not keep it

    # Update in-memory context. The user is here: they have just changed it.
    context_manager.update_last_interaction()
    context_manager.update_interruption_mode(body.mode)

    # Persist to DB
    async with get_db() as db:
        result = await db.execute(
            select(UserProfile).where(UserProfile.id == "singleton")
        )
        profile = result.scalars().first()
        if profile:
            profile.interruption_mode = body.mode
            profile.updated_at = get_clock().now(timezone.utc)
            db.add(profile)

    ctx = context_manager.get_context()
    return {
        "mode": ctx.interruption_mode,
        "attention_budget_remaining": ctx.attention_budget_remaining,
        "user_state": ctx.user_state,
    }


@router.get("/settings/screen-analysis")
async def get_screen_analysis_settings():
    """Return screenshot analysis settings for local image-folder ingestion."""
    payload = _read_screen_analysis_settings()
    if payload.get("settings_unreadable"):
        # The stored limits are unknown: omit them so the daemon keeps the last
        # limits it received instead of pruning its archive on defaults.
        payload.pop("archive_retention_days", None)
        payload.pop("archive_max_mb", None)
    return payload


def _raise_screen_analysis_settings_unreadable() -> None:
    raise HTTPException(
        status_code=409,
        detail={
            "code": "settings_unreadable",
            "message": "Stored screenshot settings are unreadable. Re-enter the archive retention days and "
                       "size cap to replace them.",
        },
    )


@router.put("/settings/screen-analysis")
async def set_screen_analysis_settings(body: ScreenAnalysisSettingsRequest):
    """Persist screenshot analysis settings for local image-folder ingestion."""
    payload = _read_screen_analysis_settings()
    if payload.get("settings_unreadable") and (body.archive_retention_days is None or body.archive_max_mb is None):
        # #1266: the stored limits are unknown. Saving now would persist the
        # defaults and a later prune would run under limits nobody chose.
        _raise_screen_analysis_settings_unreadable()
    if body.enabled is not None:
        payload["enabled"] = body.enabled
    if body.provider is not None:
        from src.model_fabric.retirement import OPENROUTER_RETIRED_REASON
        from src.observer.screen_analysis_settings import selectable_screen_analysis_providers
        if body.provider == "near_tee" and body.provider not in selectable_screen_analysis_providers():
            raise HTTPException(status_code=422, detail={"code": "near_tee_vision_slot_required",
                "message": "Set up the vision slot (screenshots) in Settings → Model and allow it first."})
        if body.provider == "own_server" and body.provider not in selectable_screen_analysis_providers():
            # ADR-040: the screenshots slot on the operator's own server.
            raise HTTPException(status_code=422, detail={"code": "own_server_vision_slot_required",
                "message": "Set up the vision slot (screenshots) in Settings → Model and allow it first."})
        if body.provider in _VALID_SCREEN_ANALYSIS_PROVIDERS and body.provider not in selectable_screen_analysis_providers():
            raise HTTPException(status_code=422, detail={"code": OPENROUTER_RETIRED_REASON,
                "message": "OpenRouter is retired (ADR-035); no cloud screenshot provider can be selected."})
        if body.provider not in _VALID_SCREEN_ANALYSIS_PROVIDERS:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Invalid provider '{body.provider}'. Must be one of: "
                    f"{', '.join(sorted(_VALID_SCREEN_ANALYSIS_PROVIDERS))}"
                ),
            )
        payload["provider"] = body.provider
    if body.model is not None:
        model = normalize_openrouter_model_identifier(body.model)
        if body.model.strip() and not model:
            raise HTTPException(
                status_code=422,
                detail="Screenshot analysis model must be an OpenRouter-qualified id such as openrouter/provider/model",
            )
        payload["model"] = model
    if body.screenshot_folder is not None:
        configured_root = body.screenshot_folder.strip()
        if configured_root:
            payload["screenshot_folder"] = _normalize_screenshot_folder_for_save(configured_root)
        else:
            payload.pop("screenshot_folder", None)
    if body.archive_max_mb is not None:
        if body.archive_max_mb < 0:
            raise HTTPException(status_code=422, detail="archive_max_mb must be >= 0")
        payload["archive_max_mb"] = body.archive_max_mb
    from src.observer.local_capture_upload import MIN_CAPTURE_STORE_CAP_MB

    if body.archive_max_mb is not None and 0 < body.archive_max_mb < MIN_CAPTURE_STORE_CAP_MB:
        # One capture may be up to 8 MiB: a smaller cap would delete every new file.
        raise HTTPException(
            status_code=422,
            detail=f"archive_max_mb must be 0 (no cap) or at least {MIN_CAPTURE_STORE_CAP_MB}",
        )
    if body.archive_retention_days is not None:
        if body.archive_retention_days < 1:
            raise HTTPException(status_code=422, detail="archive_retention_days must be >= 1")
        payload["archive_retention_days"] = body.archive_retention_days
    _strip_derived_screen_fields(payload, explicit_provider=body.provider is not None)
    _write_screen_analysis_settings(payload)
    return await get_screen_analysis_settings()


@router.post("/settings/screen-analysis/disable")
async def disable_screen_analysis():
    """Withdraw screen-analysis consent: only ever turns it off (#1209).

    Withdrawing consent never depends on a plugin, so this route is never gated
    by an interface or adapter domain (``interfaces.is_consent_withdrawal``),
    unlike ``PUT /settings/screen-analysis``, which can also turn it on.
    """
    payload = _read_screen_analysis_settings()
    if payload.get("settings_unreadable"):
        # #1266: withdrawal always succeeds, but never invents limits. Only
        # consent-off and an explicit "limits unknown" marker are stored; every
        # reader stays unreadable until both limits are re-entered.
        from src.observer.screen_analysis_settings import LIMITS_UNKNOWN_KEY
        _write_screen_analysis_settings({"enabled": False, LIMITS_UNKNOWN_KEY: True})
        return await get_screen_analysis_settings()
    payload["enabled"] = False
    _strip_derived_screen_fields(payload, explicit_provider=False)
    _write_screen_analysis_settings(payload)
    return await get_screen_analysis_settings()


@router.post("/settings/screen-analysis/screenshot-folder/pick", response_model=ScreenshotFolderPickResponse)
async def pick_screenshot_folder(request: Request):
    """Open a local native folder picker and persist the selected screenshot folder."""
    if not _is_local_request(request):
        raise HTTPException(status_code=403, detail="Screenshot folder picker is only available from localhost")
    if os.environ.get(_SCREENSHOT_FOLDER_ENV, "").strip():
        raise HTTPException(status_code=409, detail="Screenshot folder is locked by SERAPH_SCREENSHOT_FOLDER")
    if _read_screen_analysis_settings().get("settings_unreadable"):
        _raise_screen_analysis_settings_unreadable()  # #1266: never persist default limits
    selected = await _choose_screenshot_folder_with_native_dialog()
    normalized = _normalize_screenshot_folder_for_save(selected)
    payload = _read_screen_analysis_settings()
    if payload.get("settings_unreadable"):
        _raise_screen_analysis_settings_unreadable()
    payload["screenshot_folder"] = normalized
    payload["screenshot_folder_source"] = "screen-analysis-settings"
    _strip_derived_screen_fields(payload)
    _write_screen_analysis_settings(payload)
    return ScreenshotFolderPickResponse(
        screenshot_folder=normalized,
        screenshot_folder_source="screen-analysis-settings",
    )


@router.post("/settings/screen-analysis/screenshot-folder/clear-stale")
async def clear_stale_screenshot_folder_observations(request: Request):
    """Archive stale incomplete screenshot-folder rows without deleting analyzed history."""
    if not _is_local_request(request):
        raise HTTPException(status_code=403, detail="Screenshot folder cleanup is only available from localhost")
    from src.observer.screenshot_folder_source import screenshot_pipeline_filter

    screenshot_folder, _ = _screenshot_folder()
    async with get_db() as db:
        result = await db.execute(
            select(ScreenObservation)
            .where(col(ScreenObservation.blocked) == False)  # noqa: E712
            .where(screenshot_pipeline_filter())
            .order_by(col(ScreenObservation.timestamp).desc())
        )
        stale_ids: list[str] = []
        source_missing = 0
        stale_root = 0
        for observation in result.scalars().all():
            state, _status, _artifacts = _classify_screenshot_observation(observation, root=screenshot_folder)
            if state == "succeeded":
                continue
            if state == "source_missing":
                source_missing += 1
                stale_ids.append(observation.id)
            elif state == "stale_root":
                stale_root += 1
                stale_ids.append(observation.id)
        if stale_ids:
            await db.execute(
                update(ScreenObservation)
                .where(col(ScreenObservation.id).in_(stale_ids))
                .values(blocked=True)
            )
    return {
        "archived": len(stale_ids),
        "source_missing": source_missing,
        "stale_root": stale_root,
        "screenshot_folder": str(screenshot_folder),
    }


@router.get("/settings/artifact-storage")
async def get_artifact_storage_settings():
    """Return operator-visible evidence/report archive configuration."""
    report_archive_dir, report_archive_source = _report_archive_dir()
    report_dir_status = _archive_dir_status(report_archive_dir)
    screenshot_folder, screenshot_folder_source = _screenshot_folder()
    screenshot_source_result, report_receipts_result, screenshot_pipeline_result, local_runtime_proof_result = await asyncio.gather(
        _screenshot_folder_summary_fast(screenshot_folder),
        _report_receipt_summary_fast(report_archive_dir),
        _screenshot_folder_pipeline_summary_fast(screenshot_folder),
        _local_runtime_profile_proof_summary_fast(),
        return_exceptions=True,
    )
    screenshot_source = (
        _fallback_screenshot_folder_summary(screenshot_folder, status="summary_unavailable")
        if isinstance(screenshot_source_result, Exception)
        else screenshot_source_result
    )
    report_receipts = (
        {"receipt_count": 0, "last_receipt_at": None}
        if isinstance(report_receipts_result, Exception)
        else report_receipts_result
    )
    screenshot_pipeline = (
        _empty_screenshot_folder_pipeline_summary(latest_failure="analysis metadata unavailable")
        if isinstance(screenshot_pipeline_result, Exception)
        else screenshot_pipeline_result
    )
    local_runtime_proof = None if isinstance(local_runtime_proof_result, Exception) else local_runtime_proof_result
    screenshot_image_count = int(screenshot_source["image_count"] or 0)
    screenshot_observation_count = int(screenshot_pipeline["observation_count"] or 0)
    screenshot_processed_count = int(
        dict(screenshot_pipeline["analysis_status"]).get("succeeded", 0)
        if isinstance(screenshot_pipeline.get("analysis_status"), dict)
        else 0
    )
    screenshot_pipeline.update(
        {
            "folder_image_count": screenshot_image_count,
            "ingested_count": screenshot_observation_count,
            "remaining_to_ingest": max(screenshot_image_count - screenshot_observation_count, 0),
            "processed_count": screenshot_processed_count,
            "remaining_to_analyze": max(screenshot_observation_count - screenshot_processed_count, 0),
            "folder_remaining_to_analyze": max(screenshot_image_count - screenshot_processed_count, 0),
        }
    )
    screen_analysis = await get_screen_analysis_settings()
    from src.observer.local_capture_upload import MIB, capture_store_limits

    capture_store_limit_values = capture_store_limits()
    capture_store_max_mb = capture_store_limit_values[0] // MIB if capture_store_limit_values else None
    capture_store_retention_days = capture_store_limit_values[1] if capture_store_limit_values else None
    vlm_status = effective_vlm_status(live_probe=deferred_vlm_live_probe())
    chat_policy = effective_workload_policy("chat_agent")
    inference_policy = {
        "provider": "openrouter",
        "active_only": bool(settings.openrouter_provider_only),
        "api_base": "https://openrouter.ai/api/v1",
        "credential_configured": bool(settings.openrouter_api_key.strip()),
        "allowed_upstreams": [
            item.strip()
            for item in settings.openrouter_allowed_upstreams.split(",")
            if item.strip()
        ],
        "data_collection": settings.openrouter_data_collection,
        "require_parameters": bool(settings.openrouter_require_parameters),
        "zero_data_retention": bool(settings.openrouter_zero_data_retention),
        "fallbacks_allowed": bool(settings.openrouter_allow_fallbacks),
        "chat_cloud_egress": chat_policy.egress_class.value,
        "chat_cloud_consent": bool(chat_policy.cloud_egress_acknowledged),
        "chat_budget_microusd": chat_policy.max_cost_microusd,
        "status": (
            "ready"
            if (
                settings.openrouter_provider_only
                and settings.openrouter_api_key.strip()
                and chat_policy.egress_class is not EgressClass.LOCAL_ONLY
                and chat_policy.cloud_egress_acknowledged
                and bool(settings.openrouter_allowed_upstreams.strip())
                and not settings.openrouter_allow_fallbacks
                and settings.openrouter_require_parameters
                and settings.openrouter_data_collection == "deny"
                and set(chat_policy.allowed_provider_kinds) == {"openrouter"}
            )
            else "configuration_required"
        ),
    }
    return {
        "inference": inference_policy,
        "screen": {
            "analysis_enabled": screen_analysis["enabled"],
            "provider": screen_analysis["provider"],
            "model": screen_analysis["model"],
        },
        "screenshot_folder": {
            "enabled": True,
            "provider": "screenshot_folder",
            "path": str(screenshot_folder),
            "path_source": screenshot_folder_source,
            "image_count": screenshot_source["image_count"],
            "last_image_at": screenshot_source["last_image_at"],
            "last_image_at_source": screenshot_source["last_image_at_source"],
            "status": screenshot_source["status"],
            "exists": screenshot_source["exists"],
            "readable": screenshot_source["readable"],
            "summary_status": screenshot_source.get("summary_status", "ready"),
            "summary_failure": screenshot_source.get("summary_failure"),
            "stored_artifacts": ["image"],
            "capture_store": {
                "bytes": screenshot_source.get("capture_store_bytes"),
                "file_count": screenshot_source.get("capture_store_file_count"),
                "max_mb": capture_store_max_mb,
                "retention_days": capture_store_retention_days,
                "cap_scope": "per_store",
                "enforced_by": "backend",
                # "settings_unreadable": limits unknown, so nothing is pruned.
                "limits_status": "ready" if capture_store_limit_values else "settings_unreadable",
            },
            "analysis": {
                "provider": effective_screen_analysis_provider() or "not_configured",
                "model": effective_screen_analysis_model(),
                "base_url_configured": bool(settings.openrouter_api_key.strip()),
                "runtime": vlm_status,
                **screenshot_pipeline,
            },
            # #1206: the effective value (a patch row, else the environment flag).
            "auto_ingest_enabled": screenshot_folder_ingest_enabled(settings.screenshot_folder_ingest_enabled),
            "auto_ingest_interval_min": settings.screenshot_folder_ingest_interval_min,
            "auto_ingest_limit": settings.screenshot_folder_ingest_limit,
            "scan_endpoint": "/api/observer/screenshot-folder/scan",
            "inspection_endpoint": "/api/observer/screen-artifacts",
            "inspection_visibility": "localhost_only",
            "control_env": {
                "path": _SCREENSHOT_FOLDER_ENV,
                "auto_ingest_enabled": "SCREENSHOT_FOLDER_INGEST_ENABLED",
                "auto_ingest_interval": "SCREENSHOT_FOLDER_INGEST_INTERVAL_MIN",
                "auto_ingest_limit": "SCREENSHOT_FOLDER_INGEST_LIMIT",
            },
            "control_row": {"auto_ingest_enabled": SCREENSHOT_FOLDER_INGEST_ROW},
        },
        "local_runtime": {
            # The legacy provider flag can disable the active cloud phase, but
            # it must never make the retired local/GPU route executable again.
            "active": False,
            "disabled_reason": "local_inference_disabled_near_tee_only",
            "gateway_configured": bool(
                settings.local_llm_api_base.strip() or effective_vlm_base_url()
            ),
            "llm_base_url_configured": bool(settings.local_llm_api_base.strip()),
            "vlm_base_url_configured": bool(effective_vlm_base_url()),
            "vlm_runtime": vlm_status,
            "model": settings.local_model or settings.local_vlm_model or "",
            "profiles": local_runtime_profile_statuses(),
            "profile_proof": local_runtime_proof,
            "proof_command": (
                "PYTHONPATH=. uv run python ../scripts/verify_local_gemma_profiles.py "
                "--base-url ${LOCAL_LLM_API_BASE:-${SERAPH_VLM_BASE_URL}/v1}"
            ),
        },
        "reports": {
            "enabled": end_of_day_report_enabled(settings.end_of_day_report_enabled),
            "hour": settings.end_of_day_report_hour,
            "analysis_provider": (
                "llm"
                if settings.end_of_day_report_llm_enabled
                and background_inference_job_enabled("end_of_day_goal_report")
                else "llm_disabled"
            ),
            "archive_dir": str(report_archive_dir),
            "archive_dir_source": report_archive_source,
            **report_dir_status,
            "stored_artifacts": ["report_text", "report_json"],
            "receipt_count": report_receipts["receipt_count"],
            "last_receipt_at": report_receipts["last_receipt_at"],
            "control_env": {
                "archive_dir": "REPORT_ARCHIVE_DIR",
                "enabled": "END_OF_DAY_REPORT_ENABLED",
                "llm": "END_OF_DAY_REPORT_LLM_ENABLED",
            },
            "control_row": {"enabled": END_OF_DAY_REPORT_ROW},
        },
        "email": {
            "enabled": settings.email_reports_enabled,
            "preview_required": settings.email_reports_preview_required,
            "smtp_configured": bool(settings.smtp_host.strip()),
            "recipient_configured": bool(settings.email_reports_to.strip()),
            "allowlist_configured": bool(settings.email_reports_to_allowlist.strip()),
            "sender_configured": bool(settings.email_reports_from.strip()),
            "control_env": {
                "enabled": "EMAIL_REPORTS_ENABLED",
                "preview_required": "EMAIL_REPORTS_PREVIEW_REQUIRED",
                "smtp_host": "SMTP_HOST",
                "recipient": "EMAIL_REPORTS_TO",
                "allowlist": "EMAIL_REPORTS_TO_ALLOWLIST",
            },
        },
    }


@router.get("/settings/repo-sandbox")
async def get_repo_sandbox_settings():
    """Return the fixed repository worker profile and bounded readiness receipt."""

    value, configuration_error = _load_persisted_repo_sandbox_settings()
    payload = await asyncio.to_thread(
        _repo_sandbox_settings_payload,
        value,
        configuration_error=configuration_error,
    )
    return payload


@router.put("/settings/repo-sandbox")
async def set_repo_sandbox_settings(body: RepoSandboxSettingsRequest, request: Request):
    """Persist only the supported worker profile selectors.

    Resource ceilings are compiled into the profile and intentionally cannot
    be raised from this operator surface.  Host daemon provisioning remains a
    separate administrative action; changing this form never starts Docker.
    """

    if not _is_local_request(request):
        raise HTTPException(status_code=403, detail="Repository sandbox settings are localhost-only")
    from src.model_fabric.effective_policy import configuration_mutation_lock
    async with configuration_mutation_lock:
        _persist_repo_sandbox_selector_update(body)
    # Readiness/preflight work runs after the short canonical mutation fence.
    return await get_repo_sandbox_settings()


def _persist_repo_sandbox_selector_update(body: RepoSandboxSettingsRequest):
    """The existing selector owner, called under its configuration fence."""
    current, _configuration_error = _load_persisted_repo_sandbox_settings()
    updates = body.model_dump(exclude_none=True)
    try:
        candidate = RepoSandboxSettings.model_validate(
            current.model_dump(mode="json") | updates
        )
        if candidate.profile not in {"repo-python-pytest-v1", "repo-node24-npm-v1", "repo-python-pytest-publication-v1"}:
            raise ValueError("unsupported_profile")
        if candidate.node_runtime_path and (not Path(candidate.node_runtime_path).is_absolute() or len(candidate.node_runtime_path) > 512):
            raise ValueError("node_runtime_path_requires_absolute_installed_path")
        # Disabled settings may be persisted before host provisioning supplies
        # the socket/image selectors.  Keep readiness fail-closed while still
        # allowing an operator to turn the profile off and save that intent.
        if candidate.docker_socket.strip():
            RootlessDockerRepoSandbox.validate_socket(candidate.docker_socket)
        if candidate.worker_image_digest.strip():
            RootlessDockerRepoSandbox.validate_image_digest(candidate.worker_image_digest)
        if candidate.executor_kind != "local" and candidate.enabled:
            RootlessDockerRepoSandbox.validate_socket(candidate.docker_socket)
            RootlessDockerRepoSandbox.validate_image_digest(candidate.worker_image_digest)
        RepoSandboxLimits.from_settings(candidate)
    except (TypeError, ValueError, RepoSandboxError) as exc:
        raise HTTPException(status_code=422, detail={"code": "repo_sandbox_settings_invalid", "reason": str(exc)}) from exc
    try:
        _persist_repo_sandbox_settings(candidate)
    except OSError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "repo_sandbox_settings_persist_failed",
                "reason": "Use a private canonical workspace owned by the current user with non-group-writable ancestors, then retry.",
            },
        ) from exc
    # Publish only after the private file has been atomically replaced.  A
    # failed write therefore cannot leave this process executing selectors it
    # could not recover after restart.
    settings.repo_sandbox = candidate


@router.post("/settings/end-of-day-report/manual")
async def run_manual_end_of_day_report(body: ManualReportRequest, request: Request):
    """Build/store a manual end-of-day report preview or operator-acknowledged send."""
    from src.integrations.github_activity import request_lineage
    from src.scheduler.jobs.end_of_day_goal_report import run_manual_end_of_day_goal_report

    return await run_manual_end_of_day_goal_report(
        send_email=body.send_email,
        preview_acknowledged=body.preview_acknowledged,
        report_day=body.report_date,
        # The report re-collects its day's GitHub activity first (#1264); the
        # collection's audit event names the login that asked for the report.
        requested_by=request_lineage(request),
    )


@router.post("/settings/end-of-day-report/test-email")
async def send_end_of_day_report_test_email():
    """Send a guarded test email using the configured report email transport."""
    from src.scheduler.jobs.end_of_day_goal_report import send_end_of_day_report_test_email

    return await send_end_of_day_report_test_email()


@router.get("/settings/background-inference")
async def get_background_inference_settings():
    """Return per-job background inference toggles with call estimates."""
    return await background_inference_status()


@router.put("/settings/background-inference")
async def set_background_inference_settings(body: BackgroundInferenceSettingsRequest):
    """Persist per-job toggles; changes apply at each job's next run."""
    try:
        write_background_inference_settings(dict(body.jobs), replace_unreadable=body.replace_unreadable)
    except BackgroundInferenceSettingsUnreadable as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "code": SETTINGS_UNREADABLE,
                "message": "Stored toggles are unreadable. Review every job and confirm replacing them.",
            },
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "background_inference_job_invalid", "message": str(exc)}) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail={"code": "background_inference_settings_persist_failed", "message": "Toggles were not saved."},
        ) from exc
    return await background_inference_status()


def _agent_network_allowlist_payload() -> dict:
    """The saved allow-list, the entries in effect, and why any are not (#1130 slice 3)."""
    from src.execution import agent_network_allowlist as allowlist_store
    from src.tools.process_tools import _sandbox_posture

    current = allowlist_store.state()
    try:
        posture = _sandbox_posture()
    except Exception:
        logger.warning("Process sandbox probe raised", exc_info=True)
        posture = None
    if posture is None or not posture.isolated:
        reason = "sandbox_unavailable"
    elif posture.egress != "pasta":
        reason = "internet_off"
    else:
        reason = None
    effective = current.effective if reason is None else None
    return {
        "schema_version": allowlist_store.SCHEMA_VERSION,
        "entries": allowlist_store.entries(current.configured),
        "error_code": current.error_code,
        # In effect only with internet through pasta: without it there is no
        # path to this computer's loopback or the local network at all.
        "status": "inactive" if reason else ("active" if effective and not effective.empty else "empty"),
        "inactive_reason": reason,
        "inactive_detail": (None if reason is None else posture.internet_note if reason == "internet_off"
                            else "agent commands are unavailable on this host"),
        "effective_entries": allowlist_store.entries(effective) if effective is not None else [],
        "inactive_entries": list(current.inactive),
        "consent_note": effective.note() if effective is not None else None,
        "refused_ports": sorted(allowlist_store.seraph_ports()),
    }


@router.get("/settings/agent-network-allowlist")
async def get_agent_network_allowlist():
    """Local services agent commands may reach: ports on this computer and local-network hosts."""
    return await asyncio.to_thread(_agent_network_allowlist_payload)


@router.put("/settings/agent-network-allowlist")
async def set_agent_network_allowlist(body: AgentNetworkAllowListRequest):
    """Replace the allow-list (operator Settings only); a real change restarts each live network's pasta.

    Agents cannot reach this API (their private network has no path to
    Seraph) and their tools cannot write the file (registry: read-only).
    The entries in effect are part of the sandbox posture digest, so an
    approval given before the change no longer matches.
    """
    from src.execution import agent_network_allowlist as allowlist_store
    from src.tools.process_tools import process_runtime_manager

    try:
        _saved, changed = await asyncio.to_thread(allowlist_store.write, body.entries)
    except allowlist_store.AllowListInvalid as exc:
        raise HTTPException(status_code=422, detail={"code": allowlist_store.INVALID, "reason": exc.reason,
                                                     "entry": exc.index, "message": exc.message}) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail={"code": "agent_network_allowlist_persist_failed",
                                                     "message": "The allow-list was not saved."}) from exc
    applied = {"restarted": 0, "failed": 0}
    if changed:
        try:
            applied = await asyncio.to_thread(process_runtime_manager.apply_agent_network_allowlist)
        except Exception:
            # The list is saved; every launch also checks it (a stale network
            # has pasta restarted before use), so report rather than hide it.
            logger.exception("Applying the agent-network allow-list to live networks failed")
            applied = {"restarted": 0, "failed": 0, "error": "apply_failed"}
    payload = await asyncio.to_thread(_agent_network_allowlist_payload)
    return {**payload, "changed": changed, "applied": applied}


@router.get("/settings/tool-policy-mode")
async def get_tool_policy_mode():
    """Get current tool policy mode."""
    notice = await context_manager.unread_mode_notice("tool_policy_mode")
    ctx = context_manager.get_context()
    return {"mode": ctx.tool_policy_mode, **notice}


@router.put("/settings/tool-policy-mode")
async def set_tool_policy_mode(body: ToolPolicyModeRequest):
    """Update tool policy mode (safe | balanced | full)."""
    if body.mode not in _VALID_TOOL_POLICY_MODES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid mode '{body.mode}'. Must be one of: "
                f"{', '.join(sorted(_VALID_TOOL_POLICY_MODES))}"
            ),
        )

    context_manager.update_last_interaction()
    context_manager.update_tool_policy_mode(body.mode)

    async with get_db() as db:
        result = await db.execute(
            select(UserProfile).where(UserProfile.id == "singleton")
        )
        profile = result.scalars().first()
        if profile:
            profile.tool_policy_mode = body.mode
            profile.updated_at = get_clock().now(timezone.utc)
            db.add(profile)

    return {"mode": body.mode}


@router.get("/settings/approval-mode")
async def get_approval_mode():
    """Get current approval mode for high-risk actions."""
    notice = await context_manager.unread_mode_notice("approval_mode")
    ctx = context_manager.get_context()
    return {"mode": ctx.approval_mode, **notice}


@router.get("/settings/mcp-policy-mode")
async def get_mcp_policy_mode():
    """Get current MCP access policy mode."""
    notice = await context_manager.unread_mode_notice("mcp_policy_mode")
    ctx = context_manager.get_context()
    return {"mode": ctx.mcp_policy_mode, **notice}


@router.put("/settings/mcp-policy-mode")
async def set_mcp_policy_mode(body: McpPolicyModeRequest):
    """Update MCP policy mode (disabled | approval | full)."""
    if body.mode not in _VALID_MCP_POLICY_MODES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid mode '{body.mode}'. Must be one of: "
                f"{', '.join(sorted(_VALID_MCP_POLICY_MODES))}"
            ),
        )

    context_manager.update_last_interaction()
    context_manager.update_mcp_policy_mode(body.mode)

    async with get_db() as db:
        result = await db.execute(
            select(UserProfile).where(UserProfile.id == "singleton")
        )
        profile = result.scalars().first()
        if profile:
            profile.mcp_policy_mode = body.mode
            profile.updated_at = get_clock().now(timezone.utc)
            db.add(profile)

    return {"mode": body.mode}


@router.put("/settings/approval-mode")
async def set_approval_mode(body: ApprovalModeRequest):
    """Update approval mode (off | high_risk)."""
    if body.mode not in _VALID_APPROVAL_MODES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid mode '{body.mode}'. Must be one of: "
                f"{', '.join(sorted(_VALID_APPROVAL_MODES))}"
            ),
        )

    context_manager.update_last_interaction()
    context_manager.update_approval_mode(body.mode)

    async with get_db() as db:
        result = await db.execute(
            select(UserProfile).where(UserProfile.id == "singleton")
        )
        profile = result.scalars().first()
        if profile:
            profile.approval_mode = body.mode
            profile.updated_at = get_clock().now(timezone.utc)
            db.add(profile)

    return {"mode": body.mode}

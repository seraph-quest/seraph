"""Safe board-job, browser-preview, calendar-result, and artifact projections for Workflows API."""

from collections.abc import Mapping
from datetime import (
    datetime,
    timezone,
)
import hashlib
import json
import re
from typing import Any
from urllib.parse import urlsplit
from sqlmodel import select
from config.settings import settings
from src.artifacts.registry import artifact_id_for
from src.browser.task_runner import (
    BROWSER_MAX_ACTIONS,
    BROWSER_MAX_CHECKS,
    BROWSER_MAX_EXTRACT_BYTES,
    BROWSER_MAX_EXTRACT_CHARS,
    BROWSER_MAX_REQUESTS,
    BROWSER_TASK_CAPABILITY_ID,
    BROWSER_TASK_CAPABILITY_VERSION,
    BROWSER_TASK_JOB_KIND,
    browser_artifact_path_for_job,
    read_browser_artifact_bytes,
)
from src.db.models import (
    CalendarPrepReceipt,
    CalendarReadConsent,
    GoogleServiceConnection,
    Goal,
    WorkBoardAttempt,
    WorkBoardTask,
    WorkflowRunState,
)
from src.workspace import (
    WorkspaceStateClass,
    canonical_workspace_registry,
)
from src.integrations.google_calendar import (
    MAX_CALENDAR_RESULT_BYTES,
    calendar_artifact_path_for_job,
    read_calendar_result_bytes,
)

_SAFE_BOARD_JOB_ID = re.compile(r"^[A-Za-z0-9_.:/-]{1,512}$")



_SAFE_BOARD_REASON_CODES = frozenset(
    {
        "adapter_blocked",
        "capability",
        "cancelled",
        "cost_liability",
        "deadline_expired",
        "execution_blocked",
        "goal_binding_stale",
        "goal_not_active",
        "goal_revision_stale",
        "needs_input",
        "reconcile_admission_binding",
        "reconcile_external_effect",
        "transient",
        "unknown_effect",
        "verified_readback_missing",
    }
)



_PRIVATE_BOARD_RECEIPT_TOKENS = (
    "private",
    "secret",
    "credential",
    "password",
    "token",
    "prompt",
    "source",
    "payload",
)



_BROWSER_PREVIEW_STATUS_UNAVAILABLE = "unavailable"



_BROWSER_PREVIEW_MAX_CHECKS = BROWSER_MAX_CHECKS * (BROWSER_MAX_ACTIONS + 1)



_BROWSER_PREVIEW_PATH_RE = re.compile(
    r"^artifacts/work-board/browser/result-[0-9a-f]{32}\.json$"
)



_BROWSER_PREVIEW_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")



_BROWSER_PREVIEW_ALLOWED_ATTRIBUTES = frozenset(
    {"href", "title", "aria-label", "alt", "datetime", "src"}
)



_BROWSER_PREVIEW_CHECK_KINDS = frozenset(
    {"url_host", "url_path_prefix", "text_contains", "text_sha256"}
)



_CALENDAR_RESULT_STATUS_UNAVAILABLE = "unavailable"



_CALENDAR_RESULT_PATH_RE = re.compile(
    r"^artifacts/work-board/calendar/result-[0-9a-f]{32}\.json$"
)



_CALENDAR_RESULT_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")



def _safe_board_job_reference(value: Any) -> str | None:
    candidate = str(value or "").strip()
    if not candidate or not _SAFE_BOARD_JOB_ID.fullmatch(candidate):
        return None
    return candidate



def _safe_board_failure_reason(value: Any) -> str | None:
    candidate = str(value or "").strip().lower()
    if candidate in _SAFE_BOARD_REASON_CODES:
        return candidate
    if any(token in candidate for token in ("unknown", "effect", "cost", "reconcile")):
        return "unknown_effect"
    if any(token in candidate for token in ("approval", "input", "consent")):
        return "needs_input"
    if any(token in candidate for token in ("cancel", "revok")):
        return "cancelled"
    if any(token in candidate for token in ("deadline", "timeout", "rate", "failed", "failure")):
        return "transient"
    return "execution_blocked" if candidate else None



def _safe_board_receipt_token(value: Any) -> str | None:
    """Keep public receipt labels inside the established workflow token form."""

    candidate = str(value or "").strip()
    if not _WORKFLOW_SAFE_TOKEN_RE.fullmatch(candidate):
        return None
    lowered = candidate.casefold()
    if any(token in lowered for token in _PRIVATE_BOARD_RECEIPT_TOKENS):
        return None
    return candidate



def _safe_board_receipt_time(value: Any) -> str | None:
    """Preserve one bounded, timezone-aware RFC3339-like receipt timestamp."""

    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return value



def _safe_board_job_receipts(value: Any) -> list[dict[str, Any]]:
    """Return only artifact/readback identifiers for a board job projection."""

    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value[:32]:
        if not isinstance(item, dict):
            continue
        safe: dict[str, Any] = {}
        artifact_id = _safe_workflow_artifact_id(item.get("artifact_id"))
        if artifact_id is not None:
            safe["artifact_id"] = artifact_id
        for key in ("artifact_type", "status", "job_id", "child_job_id", "workflow_run_id"):
            token = _safe_board_receipt_token(item.get(key))
            if token is not None:
                safe[key] = token
        effect_id = item.get("effect_id")
        if isinstance(effect_id, str) and effect_id.strip():
            # Effect identifiers are opaque durable handles.  Preserve a
            # stable correlation value without returning the provider or
            # adapter's raw identifier to the cockpit.
            safe["effect_id_digest"] = _workflow_identity_digest(effect_id.strip())
        effect_type = _safe_board_receipt_token(item.get("effect_type"))
        if effect_type is not None:
            safe["effect_type"] = effect_type
        receipt_kind = item.get("receipt_kind")
        if receipt_kind in {"effect", "readback"}:
            safe["receipt_kind"] = receipt_kind
        if receipt_kind == "readback":
            raw_details = item.get("details")
            details = raw_details if isinstance(raw_details, dict) else {}
            if details.get("verified") is True:
                readback_id = _safe_board_receipt_token(item.get("readback_id"))
                verified_at = _safe_board_receipt_time(item.get("verified_at"))
                if readback_id is not None:
                    safe["readback_id"] = readback_id
                if verified_at is not None:
                    safe["verified_at"] = verified_at
        for key in ("verified", "exists"):
            if isinstance(item.get(key), bool):
                safe[key] = item[key]
        if item.get("size_bytes") is not None:
            try:
                safe["size_bytes"] = max(0, int(item["size_bytes"]))
            except (TypeError, ValueError, OverflowError):
                pass
        for key in ("content_sha256", "target_digest", "readback_digest"):
            digest = _safe_workflow_artifact_digest(item.get(key))
            if digest is not None:
                safe[key] = digest
        raw_details = item.get("details")
        details = raw_details if isinstance(raw_details, dict) else {}
        if item.get("learning") == "no_learning" or details.get("learning") == "no_learning":
            safe["learning"] = "no_learning"
        for key in ("file_path", "target_path"):
            path = _safe_workflow_artifact_path(item.get(key))
            if path is not None:
                safe[key] = path
        if safe:
            result.append(safe)
    return result



def _bounded_lineage_expansion(
    allowed: set[str],
    values: list[Any],
    *,
    limit: int = 256,
) -> list[str] | None:
    """Return new lineage identities only when the aggregate bound holds."""

    next_frontier: list[str] = []
    for value in values:
        identity = str(value)
        if identity not in allowed and identity not in next_frontier:
            next_frontier.append(identity)
    if len(allowed) + len(next_frontier) > limit:
        return None
    return next_frontier



def _safe_board_job_projection(run: WorkflowRunState) -> dict[str, Any]:
    """Serialize the durable run fields M3 needs without inputs or prose."""

    def loads(value: str | None, fallback: Any) -> Any:
        try:
            parsed = json.loads(value or "")
        except (TypeError, ValueError):
            return fallback
        return parsed

    safe_failure = _safe_board_failure_reason(getattr(run, "failure_reason", None))
    raw_effects = loads(getattr(run, "effect_receipts_json", None), [])
    artifacts = _safe_board_job_receipts(loads(getattr(run, "artifact_receipts_json", None), []))
    # The inspector binds artifact and readback identities together. Preserve
    # that relationship on the artifact row only after proving the exact
    # browser job/path/digest receipt pair; never weaken the client matcher.
    if (
        run.job_kind == BROWSER_TASK_JOB_KIND
        and run.capability_version == BROWSER_TASK_CAPABILITY_VERSION
        and run.owner_kind == "service"
        and run.owner_principal_id == "service:browser-task"
        and run.service_id == "service:browser-task"
        and run.status == "succeeded"
        and run.root_run_identity == run.run_identity
        and not run.parent_run_identity
        and not run.parent_job_id
        and _browser_preview_cleanup_verified(raw_effects, job_id=run.run_identity)
    ):
        expected_path = browser_artifact_path_for_job(run.run_identity)
        for artifact in artifacts:
            digest = artifact.get("content_sha256")
            if (
                artifact.get("artifact_type") != "browser_public_task_result"
                or artifact.get("exists") is not True
                or artifact.get("file_path") != expected_path
                or not digest
                or artifact.get("artifact_id") != artifact_id_for(
                    file_path=expected_path,
                    artifact_type="browser_public_task_result",
                    producer=BROWSER_TASK_JOB_KIND,
                    run_id=run.run_identity,
                    content_sha256=digest,
                )
            ):
                continue
            expected_readback = "readback-" + _browser_preview_digest(
                {"job_id": run.run_identity, "path": expected_path, "digest": digest}
            )[:32]
            for effect in raw_effects[-100:]:
                if not isinstance(effect, dict):
                    continue
                details = effect.get("details")
                verified_at = _safe_board_receipt_time(effect.get("verified_at"))
                if (
                    effect.get("receipt_kind") == "readback"
                    and effect.get("effect_type") == "browser_public_task_result"
                    and effect.get("status") in {"succeeded", "read_back", "reconciled"}
                    and effect.get("job_id") in (None, "", run.run_identity)
                    and effect.get("target_path") == expected_path
                    and effect.get("target_digest") == digest
                    and effect.get("content_sha256") == digest
                    and effect.get("readback_id") == expected_readback
                    and isinstance(details, dict)
                    and details.get("verified") is True
                    and verified_at is not None
                ):
                    artifact.update(readback_id=expected_readback, verified_at=verified_at, verified=True)
                    break
    return {
        "job_id": run.run_identity,
        "parent_job_id": getattr(run, "parent_job_id", None),
        "status": run.status,
        "goal_id": getattr(run, "goal_id", None),
        "goal_revision": getattr(run, "goal_revision", None),
        "job_kind": getattr(run, "job_kind", None),
        "capability_version": getattr(run, "capability_version", None),
        "input_digest": getattr(run, "input_digest", None),
        "authority_digest": getattr(run, "authority_digest", None),
        "run_fingerprint": getattr(run, "run_fingerprint", None),
        "idempotency": {
            "scope": getattr(run, "idempotency_scope", None),
            "key": getattr(run, "idempotency_key", None),
            "binding": getattr(run, "idempotency_binding", None),
        },
        "revision": int(getattr(run, "revision", 0) or 0),
        "attempt_count": int(getattr(run, "attempt_count", 0) or 0),
        "max_attempts": int(getattr(run, "max_attempts", 1) or 1),
        "failure_reason": safe_failure,
        "artifacts": artifacts,
        "effects": _safe_board_job_receipts(raw_effects),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }



def _browser_preview_digest(value: Any) -> str:
    """Match the browser runner's canonical identity digest."""

    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()



def _browser_preview_safe_url(value: Any) -> bool:
    """Validate the writer's redacted final URL without returning it."""

    if not isinstance(value, str) or not value:
        return False
    try:
        if len(value.encode("utf-8")) > 2 * 1024:
            return False
    except UnicodeEncodeError:
        return False
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        return False
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except (TypeError, ValueError):
        return False
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or parsed.fragment
        or "\\" in parsed.path
        or any(segment in {".", ".."} for segment in parsed.path.split("/"))
    ):
        return False
    return True



def _browser_preview_safe_text(value: Any, *, max_bytes: int) -> str | None:
    if not isinstance(value, str) or "\x00" in value:
        return None
    try:
        if len(value.encode("utf-8")) > max_bytes:
            return None
    except UnicodeEncodeError:
        return None
    return value



def _browser_preview_extracts(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list) or len(value) > BROWSER_MAX_ACTIONS:
        return None
    result: list[dict[str, Any]] = []
    expected_keys = {"action_index", "kind", "selector", "attribute", "value"}
    for item in value:
        if not isinstance(item, Mapping) or set(item) != expected_keys:
            return None
        action_index = item.get("action_index")
        if type(action_index) is not int or not 0 <= action_index < BROWSER_MAX_ACTIONS:
            return None
        if item.get("kind") != "extract":
            return None
        selector = _browser_preview_safe_text(item.get("selector"), max_bytes=2 * 1024)
        extracted = _browser_preview_safe_text(
            item.get("value"),
            max_bytes=BROWSER_MAX_EXTRACT_BYTES,
        )
        if (
            selector is None
            or extracted is None
            or len(extracted) > BROWSER_MAX_EXTRACT_CHARS
        ):
            return None
        attribute = item.get("attribute")
        if attribute is not None:
            attribute = _browser_preview_safe_text(attribute, max_bytes=64)
            if attribute not in _BROWSER_PREVIEW_ALLOWED_ATTRIBUTES:
                return None
        result.append(
            {
                "action_index": action_index,
                "kind": "extract",
                "attribute": attribute,
                "value": extracted,
                # The selector is validated against the writer shape but is
                # intentionally omitted from the operator response.
                "selector_digest": _browser_preview_digest(selector),
            }
        )
    return result



def _browser_preview_checks(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list) or len(value) > _BROWSER_PREVIEW_MAX_CHECKS:
        return None
    result: list[dict[str, Any]] = []
    expected_keys = {
        "action_index",
        "kind",
        "selector_digest",
        "expected_digest",
        "actual_digest",
        "passed",
    }
    for item in value:
        if not isinstance(item, Mapping) or set(item) != expected_keys:
            return None
        action_index = item.get("action_index")
        if action_index is not None and (
            type(action_index) is not int
            or not -1 <= action_index < BROWSER_MAX_ACTIONS
        ):
            return None
        kind = item.get("kind")
        if kind not in _BROWSER_PREVIEW_CHECK_KINDS:
            return None
        selector_digest = item.get("selector_digest")
        if selector_digest is not None and (
            not isinstance(selector_digest, str)
            or not _BROWSER_PREVIEW_DIGEST_RE.fullmatch(selector_digest)
        ):
            return None
        expected_digest = item.get("expected_digest")
        if not isinstance(expected_digest, str) or not _BROWSER_PREVIEW_DIGEST_RE.fullmatch(expected_digest):
            return None
        actual_digest = item.get("actual_digest")
        if actual_digest is not None and (
            not isinstance(actual_digest, str)
            or not _BROWSER_PREVIEW_DIGEST_RE.fullmatch(actual_digest)
        ):
            return None
        if type(item.get("passed")) is not bool:
            return None
        result.append(
            {
                "action_index": action_index,
                "kind": kind,
                "selector_digest": selector_digest,
                "expected_digest": expected_digest,
                "actual_digest": actual_digest,
                "passed": item["passed"],
            }
        )
    return result



def _browser_preview_cleanup_verified(effects: Any, *, job_id: str) -> bool:
    if not isinstance(effects, list):
        return False
    for item in reversed(effects[-100:]):
        if not isinstance(item, Mapping):
            continue
        if item.get("receipt_kind") != "effect" or item.get("effect_type") != "browser_context_cleanup":
            continue
        if item.get("status") != "succeeded":
            continue
        if item.get("job_id") not in (None, "", job_id):
            continue
        details = item.get("details")
        if not isinstance(details, Mapping) or details.get("memory_status") != "no_learning":
            continue
        cleanup_status = details.get("cleanup_status")
        if cleanup_status == "cleanup_verified" and details.get("context_not_started") is False:
            return True
        if cleanup_status == "not_needed" and details.get("context_not_started") is True:
            return True
    return False



def _browser_preview_projection(
    run: WorkflowRunState,
    *,
    task: WorkBoardTask | None,
    attempt: WorkBoardAttempt | None,
    goal: Goal | None,
) -> dict[str, Any] | None:
    """Return the verified browser result body for one owned root.

    Every identity, receipt, file, and schema check is server-derived.  The
    caller supplies no path or artifact selector, and all failures collapse to
    ``None`` so the authenticated metadata route remains useful and bounded.
    """

    if task is None or attempt is None or goal is None:
        return None
    task_id = _safe_board_job_reference(getattr(task, "task_id", None))
    attempt_id = _safe_board_job_reference(getattr(attempt, "attempt_id", None))
    job_id = _safe_board_job_reference(getattr(run, "run_identity", None))
    if not task_id or not attempt_id or not job_id:
        return None
    expected_job_id = f"browser-task:{task_id}:{attempt_id}"
    if job_id != expected_job_id or getattr(attempt, "workflow_run_id", None) != expected_job_id:
        return None
    if (
        task.capability_id != BROWSER_TASK_CAPABILITY_ID
        or task.owner_principal_id != goal.owner_principal_id
        or task.owner_session_id != goal.owner_session_id
        or task.goal_id != goal.id
        or type(task.goal_revision) is not int
        or task.goal_revision < 1
        or goal.revision != task.goal_revision
        or attempt.task_id != task.task_id
        or run.status != "succeeded"
        or run.job_kind != BROWSER_TASK_JOB_KIND
        or run.capability_version != BROWSER_TASK_CAPABILITY_VERSION
        or run.owner_kind != "service"
        or run.owner_principal_id != "service:browser-task"
        or run.service_id != "service:browser-task"
        or run.root_run_identity != expected_job_id
        or run.parent_run_identity not in (None, "")
        or run.parent_job_id not in (None, "")
        or run.session_id != task.owner_session_id
        or run.operator_session_id != task.owner_session_id
        or run.goal_id != task.goal_id
        or run.goal_revision != task.goal_revision
    ):
        return None

    def _loads(value: str | None) -> Any:
        try:
            return json.loads(value or "")
        except (TypeError, ValueError):
            return None

    artifacts = _loads(getattr(run, "artifact_receipts_json", None))
    effects = _loads(getattr(run, "effect_receipts_json", None))
    if not _browser_preview_cleanup_verified(effects, job_id=expected_job_id):
        return None
    expected_path = browser_artifact_path_for_job(expected_job_id)
    if not _BROWSER_PREVIEW_PATH_RE.fullmatch(expected_path):
        return None

    artifact: Mapping[str, Any] | None = None
    if isinstance(artifacts, list):
        for item in reversed(artifacts[-100:]):
            if not isinstance(item, Mapping):
                continue
            if item.get("job_id") not in (None, "", expected_job_id):
                continue
            if (
                item.get("exists") is True
                and item.get("artifact_type") == "browser_public_task_result"
                and item.get("file_path") == expected_path
                and isinstance(item.get("content_sha256"), str)
                and _BROWSER_PREVIEW_DIGEST_RE.fullmatch(item["content_sha256"])
            ):
                expected_artifact_id = artifact_id_for(
                    file_path=expected_path,
                    artifact_type="browser_public_task_result",
                    producer=BROWSER_TASK_JOB_KIND,
                    run_id=expected_job_id,
                    content_sha256=item["content_sha256"],
                )
                if item.get("artifact_id") != expected_artifact_id:
                    continue
                if item.get("size_bytes") is not None and (
                    type(item.get("size_bytes")) is not int
                    or not 0 <= item["size_bytes"] <= BROWSER_MAX_EXTRACT_BYTES
                ):
                    continue
                artifact = item
                break
    if artifact is None:
        return None
    artifact_digest = artifact["content_sha256"]
    readback: Mapping[str, Any] | None = None
    if isinstance(effects, list):
        for item in reversed(effects[-100:]):
            if not isinstance(item, Mapping):
                continue
            if item.get("job_id") not in (None, "", expected_job_id):
                continue
            if (
                item.get("receipt_kind") != "readback"
                or item.get("effect_type") != "browser_public_task_result"
                or item.get("status") not in {"succeeded", "read_back", "reconciled"}
                or item.get("target_path") != expected_path
                or item.get("target_digest") != artifact_digest
                or item.get("content_sha256") != artifact_digest
                or item.get("details") is not None
                and (
                    not isinstance(item.get("details"), Mapping)
                    or item["details"].get("verified") is not True
                )
            ):
                continue
            details = item.get("details")
            if not isinstance(details, Mapping) or details.get("verified") is not True:
                continue
            verified_at = _safe_board_receipt_time(item.get("verified_at"))
            expected_readback_id = "readback-" + _browser_preview_digest(
                {"job_id": expected_job_id, "path": expected_path, "digest": artifact_digest}
            )[:32]
            if item.get("readback_id") != expected_readback_id or verified_at is None:
                continue
            if details.get("size_bytes") is not None and (
                type(details.get("size_bytes")) is not int
                or not 0 <= details["size_bytes"] <= BROWSER_MAX_EXTRACT_BYTES
            ):
                continue
            readback = item
            break
    if readback is None:
        return None

    payload_bytes = read_browser_artifact_bytes(
        expected_path,
        workspace_root=settings.workspace_dir,
        max_bytes=BROWSER_MAX_EXTRACT_BYTES,
    )
    if payload_bytes is None or hashlib.sha256(payload_bytes).hexdigest() != artifact_digest:
        return None
    if artifact.get("size_bytes") is not None and artifact["size_bytes"] != len(payload_bytes):
        return None
    readback_details = readback.get("details")
    if (
        isinstance(readback_details, Mapping)
        and readback_details.get("size_bytes") is not None
        and readback_details["size_bytes"] != len(payload_bytes)
    ):
        return None
    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, Mapping) or set(payload) != {
        "schema_version",
        "capability_id",
        "task_id",
        "attempt_id",
        "final_url",
        "extracts",
        "checks",
        "request_count",
    }:
        return None
    if (
        type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
        or payload.get("capability_id") != BROWSER_TASK_CAPABILITY_ID
        or payload.get("task_id") != task.task_id
        or payload.get("attempt_id") != attempt.attempt_id
        or not _browser_preview_safe_url(payload.get("final_url"))
        or type(payload.get("request_count")) is not int
        or not 0 <= payload["request_count"] <= BROWSER_MAX_REQUESTS
    ):
        return None
    extracts = _browser_preview_extracts(payload.get("extracts"))
    checks = _browser_preview_checks(payload.get("checks"))
    if extracts is None or checks is None:
        return None
    return {
        "schema_version": 1,
        "capability_id": BROWSER_TASK_CAPABILITY_ID,
        "artifact_id": artifact["artifact_id"],
        "readback_id": readback["readback_id"],
        "content_sha256": artifact_digest,
        "file_path": expected_path,
        "extracts": extracts,
        "checks": checks,
        "request_count": payload["request_count"],
    }



def _calendar_result_text(value: Any, *, max_bytes: int) -> str | None:
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    try:
        if len(value.encode("utf-8")) > max_bytes:
            return None
    except UnicodeEncodeError:
        return None
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in value):
        return None
    return value



def _calendar_result_digest(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.removeprefix("sha256:").lower()
    return candidate if _CALENDAR_RESULT_DIGEST_RE.fullmatch(candidate) else None



def _calendar_result_list(value: Any) -> list[str] | None:
    if not isinstance(value, list) or len(value) > 8:
        return None
    result: list[str] = []
    for item in value:
        text = _calendar_result_text(item, max_bytes=400)
        if text is None:
            return None
        result.append(text)
    return result



async def _calendar_result_projection(
    run: WorkflowRunState,
    *,
    db: Any,
    task: WorkBoardTask | None,
    attempt: WorkBoardAttempt | None,
    goal: Goal | None,
) -> dict[str, Any] | None:
    """Read one verified calendar artifact after the full owner/retention fence."""

    if task is None or attempt is None or goal is None:
        return None
    task_id = _safe_board_job_reference(getattr(task, "task_id", None))
    attempt_id = _safe_board_job_reference(getattr(attempt, "attempt_id", None))
    job_id = _safe_board_job_reference(getattr(run, "run_identity", None))
    if not task_id or not attempt_id or not job_id:
        return None
    expected_job_id = calendar_artifact_path_for_job(job_id)
    from src.integrations.google_calendar import calendar_job_id

    expected_root = calendar_job_id(task.owner_principal_id, task_id, attempt_id)
    if (
        job_id != expected_root
        or getattr(attempt, "workflow_run_id", None) != expected_root
        or task.capability_id != "calendar.meeting-prep.v1"
        or task.owner_principal_id != goal.owner_principal_id
        or task.owner_session_id != goal.owner_session_id
        or task.goal_id != goal.id
        or type(task.goal_revision) is not int
        or task.goal_revision < 1
        or goal.revision != task.goal_revision
        or attempt.task_id != task.task_id
        or run.status != "succeeded"
        or run.job_kind != "calendar_meeting_prep"
        or run.capability_version != "1"
        or run.owner_kind != "user"
        or run.owner_principal_id != task.owner_principal_id
        or run.service_id not in (None, "")
        or run.root_run_identity != expected_root
        or run.parent_run_identity not in (None, "")
        or run.parent_job_id not in (None, "")
        or run.session_id != task.owner_session_id
        or run.operator_session_id != task.owner_session_id
        or run.goal_id != task.goal_id
        or run.goal_revision != task.goal_revision
    ):
        return None
    if not _CALENDAR_RESULT_PATH_RE.fullmatch(expected_job_id):
        return None
    receipt = (
        await db.execute(
            select(CalendarPrepReceipt).where(
                CalendarPrepReceipt.owner_principal_id == task.owner_principal_id,
                CalendarPrepReceipt.owner_session_id == task.owner_session_id,
                CalendarPrepReceipt.task_id == task.task_id,
                CalendarPrepReceipt.attempt_id == attempt.attempt_id,
                CalendarPrepReceipt.durable_job_id == expected_root,
                CalendarPrepReceipt.goal_id == task.goal_id,
                CalendarPrepReceipt.goal_revision == task.goal_revision,
                CalendarPrepReceipt.status == "succeeded",
                CalendarPrepReceipt.memory_status == "no_learning",
            )
        )
    ).scalar_one_or_none()
    if receipt is None:
        return None
    consent = (
        await db.execute(
            select(CalendarReadConsent).where(
                CalendarReadConsent.consent_id == receipt.consent_id,
                CalendarReadConsent.owner_principal_id == task.owner_principal_id,
                CalendarReadConsent.owner_session_id == task.owner_session_id,
            )
        )
    ).scalar_one_or_none()
    connection = (
        await db.execute(
            select(GoogleServiceConnection).where(
                GoogleServiceConnection.connection_id == receipt.connection_id,
                GoogleServiceConnection.owner_principal_id == task.owner_principal_id,
                GoogleServiceConnection.owner_session_id == task.owner_session_id,
            )
        )
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if (
        consent is None
        or connection is None
        or consent.state != "active"
        or connection.state != "active"
        or consent.revision != receipt.consent_revision
        or connection.revision != receipt.connection_revision
        or consent.expires_at is None
        or (consent.expires_at.replace(tzinfo=timezone.utc) if consent.expires_at.tzinfo is None else consent.expires_at) <= now
    ):
        return None
    artifact_digest = _calendar_result_digest(receipt.content_sha256)
    artifact_id = _safe_workflow_artifact_id(receipt.artifact_id)
    readback_id = _safe_board_receipt_token(receipt.readback_id)
    if (
        not artifact_digest
        or artifact_id is None
        or readback_id is None
        or receipt.file_path != expected_job_id
    ):
        return None
    try:
        artifacts = json.loads(run.artifact_receipts_json or "[]")
        effects = json.loads(run.effect_receipts_json or "[]")
    except (TypeError, ValueError):
        return None
    if not isinstance(artifacts, list) or not isinstance(effects, list):
        return None
    if not any(
        isinstance(item, Mapping)
        and item.get("exists") is True
        and item.get("artifact_type") == "calendar_meeting_prep_result"
        and item.get("artifact_id") == artifact_id
        and item.get("file_path") == expected_job_id
        and item.get("content_sha256") == artifact_digest
        for item in artifacts[-100:]
    ):
        return None
    verified_at: str | None = None
    for item in reversed(effects[-100:]):
        if not isinstance(item, Mapping):
            continue
        details = item.get("details")
        if (
            item.get("receipt_kind") == "readback"
            and item.get("effect_type") == "calendar_meeting_prep_result"
            and item.get("status") in {"succeeded", "read_back", "reconciled"}
            and item.get("readback_id") == readback_id
            and item.get("target_path") == expected_job_id
            and item.get("target_digest") == artifact_digest
            and item.get("content_sha256") == artifact_digest
            and isinstance(details, Mapping)
            and details.get("verified") is True
            and details.get("memory_status") == "no_learning"
        ):
            verified_at = _safe_board_receipt_time(item.get("verified_at"))
            break
    if verified_at is None:
        return None
    payload_bytes = read_calendar_result_bytes(
        expected_job_id,
        workspace_root=settings.workspace_dir,
        max_bytes=MAX_CALENDAR_RESULT_BYTES,
    )
    if payload_bytes is None or hashlib.sha256(payload_bytes).hexdigest() != artifact_digest:
        return None
    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, TypeError, ValueError):
        return None
    if not isinstance(payload, Mapping) or set(payload) != {
        "schema_version",
        "event_key",
        "event_revision",
        "summary",
        "agenda",
        "questions",
        "risks",
        "preparation_steps",
    }:
        return None
    if type(payload.get("schema_version")) is not int or payload.get("schema_version") != 1:
        return None
    event_key = _calendar_result_digest(payload.get("event_key"))
    event_revision = _calendar_result_digest(payload.get("event_revision"))
    if event_key is None or event_revision is None or receipt.event_key.removeprefix("sha256:") != event_key or receipt.event_revision_read_1.removeprefix("sha256:") != event_revision or receipt.event_revision_read_2.removeprefix("sha256:") != event_revision:
        return None
    summary = _calendar_result_text(payload.get("summary"), max_bytes=1200)
    agenda = _calendar_result_list(payload.get("agenda"))
    questions = _calendar_result_list(payload.get("questions"))
    risks = _calendar_result_list(payload.get("risks"))
    preparation_steps = _calendar_result_list(payload.get("preparation_steps"))
    if summary is None or agenda is None or questions is None or risks is None or preparation_steps is None:
        return None
    return {
        "schema_version": 1,
        "capability_id": "calendar.meeting-prep.v1",
        "artifact_id": artifact_id,
        "readback_id": readback_id,
        "file_path": expected_job_id,
        "content_sha256": artifact_digest,
        "event_key": payload["event_key"],
        "event_revision": payload["event_revision"],
        "summary": summary,
        "agenda": agenda,
        "questions": questions,
        "risks": risks,
        "preparation_steps": preparation_steps,
    }



_WORKFLOW_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")



_WORKFLOW_SAFE_ARTIFACT_ID_RE = re.compile(r"^art_[0-9a-f]{24}$")



_WORKFLOW_SAFE_ARTIFACT_DIGEST_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$", re.IGNORECASE)



_WORKFLOW_ARTIFACT_SECRET_PARTS = frozenset(
    {
        ".aws",
        ".azure",
        ".config",
        ".docker",
        ".gnupg",
        ".ssh",
        "credential",
        "credentials",
        "private",
        "secret",
        "secrets",
        "token",
        "tokens",
        "vault",
    }
)



_WORKFLOW_ARTIFACT_SECRET_NAMES = frozenset(
    {
        ".env",
        ".env.dev",
        ".env.local",
        ".env.production",
        ".npmrc",
        ".pypirc",
        "credentials",
        "credentials.json",
        "google_credentials.json",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_rsa",
        "known_hosts",
        "private_key",
    }
)



_WORKFLOW_ARTIFACT_SECRET_NAME_TOKENS = (
    "api-key",
    "api_key",
    "apikey",
    "credential",
    "password",
    "private",
    "secret",
    "token",
)



_WORKFLOW_ARTIFACT_SECRET_SUFFIXES = (".key", ".p12", ".pem", ".pfx")



def _workflow_identity_digest(run_identity: str) -> str:
    return hashlib.sha256(str(run_identity).encode("utf-8", errors="replace")).hexdigest()[:16]



def _safe_workflow_token(value: Any, *, fallback: str) -> str:
    candidate = str(value or "").strip()
    if _WORKFLOW_SAFE_TOKEN_RE.fullmatch(candidate):
        return candidate
    return fallback



def _safe_workflow_count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0



def _safe_workflow_step_id(value: Any) -> str:
    """Preserve distinct checkpoint identities without exposing raw input."""
    candidate = str(value or "").strip()
    if not candidate:
        return "redacted_workflow_step"
    digest = hashlib.sha256(candidate.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"redacted_workflow_step_{digest}"



def _safe_workflow_artifact_path(value: Any) -> str | None:
    """Return a canonical workspace artifact path without exposing host paths."""
    if not isinstance(value, str):
        return None
    candidate = value.strip().replace("\\", "/")
    if not candidate or len(candidate) > 512 or "\x00" in candidate:
        return None
    parts = candidate.split("/")
    if (
        candidate.startswith("/")
        or any(part in {"", ".", ".."} for part in parts)
        or any(not (char.isalnum() or char in " ./_-") for char in candidate)
    ):
        return None
    lower_parts = {part.lower() for part in parts}
    file_name = parts[-1].lower()
    if (
        lower_parts & _WORKFLOW_ARTIFACT_SECRET_PARTS
        or file_name in _WORKFLOW_ARTIFACT_SECRET_NAMES
        or file_name.endswith(_WORKFLOW_ARTIFACT_SECRET_SUFFIXES)
        or any(token in file_name for token in _WORKFLOW_ARTIFACT_SECRET_NAME_TOKENS)
    ):
        return None
    try:
        state_class = canonical_workspace_registry(settings.workspace_dir).classify_path(candidate)
    except Exception:
        return None
    if state_class is not WorkspaceStateClass.CANONICAL:
        return None
    return candidate



def _safe_workflow_artifact_digest(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not _WORKFLOW_SAFE_ARTIFACT_DIGEST_RE.fullmatch(candidate):
        return None
    if candidate.lower().startswith("sha256:"):
        candidate = candidate[7:]
    return candidate.lower()



def _safe_workflow_artifact_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate if _WORKFLOW_SAFE_ARTIFACT_ID_RE.fullmatch(candidate) else None

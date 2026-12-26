"""Workflow identity, goal binding, approval context, action handles, and run projections."""

import hashlib
import logging
import os
from typing import Any
from fastapi import (
    HTTPException,
    Request,
)
from config.settings import settings
from src.artifacts.registry import artifact_id_for
from src.audit.repository import audit_repository
from src.extensions.registry import ExtensionRegistry
from src.extensions.registry import default_manifest_roots_for_workspace
from src.goals.repository import (
    deserialize_success_criterion,
    goal_repository,
)
from src.workflows.loader import parse_workflow_content
from src.workflows.durable_state import _safe_operator_recovery_target
from src.workflows.job_runtime import durable_lease_id
from src.workflows.run_identity import parse_workflow_run_identity

from src.api.workflows_models import _WORKFLOW_FILENAME_RE
from src.api.workflows_projections import (
    _safe_workflow_artifact_digest,
    _safe_workflow_artifact_id,
    _safe_workflow_artifact_path,
    _safe_workflow_count,
    _safe_workflow_step_id,
    _safe_workflow_token,
    _workflow_identity_digest,
)

logger = logging.getLogger(__name__)

_WORKFLOW_CONTROL_ACTIONS = frozenset(
    {
        "pause",
        "resume",
        "retry",
        "repair",
        "branch",
        "compare",
        "revoke",
        "quarantine",
        "handoff",
        "rollback",
        "audit",
        "replay",
        "runbook",
    }
)



_WORKFLOW_REPLAY_ACTIONS = frozenset({"resume", "retry", "repair", "branch", "replay"})



_WORKFLOW_INSPECTION_ACTIONS = frozenset({"audit"})



_WORKFLOW_IDENTITY_BOUND_ACTIONS = frozenset(
    _WORKFLOW_CONTROL_ACTIONS - _WORKFLOW_INSPECTION_ACTIONS
)



_WORKFLOW_REPLAY_BLOCK_REASONS = frozenset(
    {
        "approval_context_changed",
        "approval_context_missing",
        "workflow_disabled",
        "workflow_unavailable",
        "pending_approval",
        "secret_ref_surface",
        "secret_bearing_boundary",
        "high_risk_requires_manual_reentry",
        "durable_projection_missing",
        "workflow_approval_ambiguous",
        "workflow_candidate_stale",
        "workflow_candidate_unavailable",
    }
)



_WORKFLOW_SAFE_REFUSAL_CODES = _WORKFLOW_REPLAY_BLOCK_REASONS | {
    "document_original_attempt_required",
    "workflow_control_refused",
    "workflow_control_action_unsupported",
    "workflow_control_failed",
    "workflow_control_lease_blocked",
    "workflow_recovery_blocked",
    "workflow_transition_blocked",
    "workflow_transition_unavailable",
    "workflow_control_state_unavailable",
    "workflow_replay_blocked",
    "workflow_approval_gate_blocked",
    "active_lease_owned_by_another_worker",
    "active_owner_lease_required",
    "revision_mismatch",
    "receiver_authority_not_accepted",
    "missing_delegated_artifact_review_approval",
    "workflow_run_not_found",
    "workflow_run_not_persisted",
    "workflow_checkpoint_not_found",
    "workflow_checkpoint_not_reusable",
    "workflow_resume_plan_refused",
    "workflow_owner_mismatch",
    "lease_mismatch",
    "transition_binding_missing",
    "transition_owner_mismatch",
    "workflow_control_fence_blocked",
    "workflow_action_handle_invalid",
    "workflow_action_handle_mismatch",
    "workflow_identity_binding_missing",
    "workflow_identity_binding_mismatch",
    "workflow_goal_unavailable",
    "stale_goal_revision",
    "workflow_criterion_stale",
    "workflow_plan_revision_stale",
    "workflow_approval_ambiguous",
    "workflow_candidate_stale",
    "workflow_candidate_unavailable",
}



def _workflow_requested_step_id(run: dict[str, Any], value: Any) -> str | None:
    """Resolve a cockpit checkpoint handle back to its trusted step id.

    The API projection only exposes a digest, while the durable transition and
    WorkflowTool restore path retain the validated raw id.  Resolution is
    scoped to this run and must be unambiguous before a control can proceed.
    """
    requested = str(value or "").strip()
    if not requested:
        return None
    candidates: list[str] = []
    for candidate in run.get("checkpoint_candidates") or []:
        if isinstance(candidate, dict):
            step_id = str(candidate.get("step_id") or "").strip()
            if step_id and step_id not in candidates:
                candidates.append(step_id)
    for step in run.get("step_records") or []:
        if isinstance(step, dict):
            step_id = str(step.get("id") or "").strip()
            if step_id and step_id not in candidates:
                candidates.append(step_id)
    for field_name in ("resume_from_step", "last_completed_step_id"):
        step_id = str(run.get(field_name) or "").strip()
        if step_id and step_id not in candidates:
            candidates.append(step_id)
    for step_id_value in run.get("continued_error_steps") or []:
        step_id = str(step_id_value or "").strip()
        if step_id and step_id not in candidates:
            candidates.append(step_id)
    if requested in candidates:
        return requested
    if requested.startswith("redacted_workflow_step_"):
        matches = [step_id for step_id in candidates if _safe_workflow_step_id(step_id) == requested]
        if len(matches) == 1:
            return matches[0]
    return requested



def _validate_workflow_action_handle(
    handle: Any,
    *,
    run: dict[str, Any],
    run_identity: str,
    action: str,
) -> str | None:
    """Validate a safe cockpit handle before resolving it to trusted state."""
    if not isinstance(handle, dict):
        raise HTTPException(status_code=422, detail="workflow_action_handle_invalid")
    if handle.get("kind") != "workflow_control" or handle.get("requires_live_control") is not True:
        raise HTTPException(status_code=422, detail="workflow_action_handle_invalid")
    handle_action = _safe_workflow_action(handle.get("action"))
    if handle_action != action:
        raise HTTPException(status_code=409, detail="workflow_action_handle_mismatch")
    handle_run_identity = str(handle.get("run_identity") or "").strip()
    if handle_run_identity not in {run_identity, _safe_workflow_identity(run_identity)}:
        raise HTTPException(status_code=409, detail="workflow_action_handle_mismatch")
    expected_thread = _safe_workflow_token(run.get("thread_id") or run.get("session_id"), fallback="")
    handle_thread = str(handle.get("thread_id") or "").strip()
    if handle_thread and expected_thread and handle_thread != expected_thread:
        raise HTTPException(status_code=409, detail="workflow_action_handle_mismatch")
    handle_step = str(handle.get("step_id") or "").strip()
    if handle_step and not handle_step.startswith("redacted_workflow_step_"):
        raise HTTPException(status_code=422, detail="workflow_action_handle_invalid")
    return _workflow_requested_step_id(run, handle_step) if handle_step else None



def _workflow_operator_owner(principal_id: str, session_id: str) -> str:
    """Use a stable per-operator/session lease owner without leaking identity."""
    principal_digest = hashlib.sha256(principal_id.encode("utf-8", errors="replace")).hexdigest()[:16]
    session_digest = hashlib.sha256(session_id.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"operator:{principal_digest}:{session_digest}"



def _workflow_owner_is_bound(run: dict[str, Any], principal_id: str) -> bool:
    """Require a durable user owner before exposing or changing recovery state."""
    owner_kind = str(run.get("owner_kind") or "").strip().lower()
    owner_principal_id = str(run.get("owner_principal_id") or "").strip()
    return (
        owner_kind == "user"
        and bool(owner_principal_id)
        and owner_principal_id == principal_id
    )



def _workflow_conversation_id(run: dict[str, Any]) -> str:
    """Return the durable conversation scope for a workflow run."""
    return str(
        _workflow_run_identity_value(
            run,
            "conversation_id",
            "approval_conversation_id",
            "session_id",
            "thread_id",
        )
        or ""
    ).strip()



def _workflow_operator_session_id(run: dict[str, Any]) -> str:
    """Return the durable browser authentication owner for a run."""
    return str(
        _workflow_run_identity_value(
            run,
            "operator_session_id",
            "approval_owner_operator_session_id",
            "approval_owner_auth_session_id",
        )
        or ""
    ).strip()



def _workflow_recovery_identity_detail(
    *,
    run: dict[str, Any],
    run_identity: str,
    operator_session_id: str,
) -> str | None:
    """Require both conversation and auth-session bindings to be exact.

    ``run_identity`` encodes the execution conversation.  The authenticated
    browser session is persisted separately on the run and must match the
    current operator session; equating the two would reject valid recovery
    after a browser refresh or session rotation.
    """
    try:
        identity_conversation, _tool_name, _fingerprint, _discriminator = parse_workflow_run_identity(
            run_identity
        )
    except (TypeError, ValueError):
        return "workflow_identity_binding_missing"
    conversation_id = _workflow_conversation_id(run)
    if not conversation_id or not identity_conversation or conversation_id != identity_conversation:
        return "workflow_identity_binding_mismatch"
    bound_operator_session = _workflow_operator_session_id(run)
    if not bound_operator_session or not operator_session_id or bound_operator_session != operator_session_id:
        return "workflow_owner_mismatch"
    return None



def _workflow_identity_binding_detail(
    *,
    run: dict[str, Any],
    run_identity: str,
    operator_context: dict[str, Any] | None,
    require_plan_revision: bool = False,
) -> str | None:
    """Require the caller to echo the server-owned goal/run identity exactly."""
    context = _raw if isinstance(_raw := operator_context, dict) else {}
    expected_run_identity = str(run.get("run_identity") or run_identity).strip()
    supplied_run_identity = str(context.get("workflow_run_identity") or "").strip()
    if not expected_run_identity or not supplied_run_identity:
        return "workflow_identity_binding_missing"
    if supplied_run_identity != expected_run_identity:
        return "workflow_identity_binding_mismatch"

    required_fields = ("goal_id", "criterion_id", "goal_revision")
    for field_name in required_fields:
        expected = run.get(field_name)
        supplied = context.get(field_name)
        if expected is None or supplied is None:
            return "workflow_identity_binding_missing"
        if field_name == "goal_revision":
            expected_revision = _positive_json_integer(expected)
            supplied_revision = _positive_json_integer(supplied)
            if expected_revision is None or supplied_revision is None:
                return "workflow_identity_binding_missing"
            if expected_revision != supplied_revision:
                return "workflow_identity_binding_mismatch"
        elif str(expected).strip() != str(supplied).strip():
            return "workflow_identity_binding_mismatch"

    expected_candidate_id = run.get("candidate_id")
    expected_candidate = str(expected_candidate_id or "").strip()
    supplied_candidate = str(context.get("candidate_id") or "").strip()
    if expected_candidate != supplied_candidate:
        if expected_candidate and supplied_candidate:
            return "workflow_identity_binding_mismatch"
        return "workflow_identity_binding_missing"

    expected_plan_revision = run.get("plan_revision")
    if require_plan_revision and expected_plan_revision is None:
        return "workflow_identity_binding_missing"
    if expected_plan_revision is not None:
        supplied_plan_revision = context.get("plan_revision")
        if supplied_plan_revision is None:
            return "workflow_identity_binding_missing"
        expected_revision = _positive_json_integer(expected_plan_revision)
        supplied_revision = _positive_json_integer(supplied_plan_revision)
        if expected_revision is None or supplied_revision is None:
            return "workflow_identity_binding_missing"
        if expected_revision != supplied_revision:
            return "workflow_identity_binding_mismatch"
    return None



def _positive_json_integer(value: Any) -> int | None:
    """Accept only positive JSON integer values for authority revisions."""
    if type(value) is not int or value <= 0:
        return None
    return value



def _workflow_authority_budget_microusd(run: dict[str, Any]) -> int | None:
    authority = run.get("declared_authority")
    if not isinstance(authority, dict):
        authority = run.get("approval_context")
    if not isinstance(authority, dict):
        return None
    value: Any = None
    found = False
    for field_name in ("budget_microusd", "max_budget_microusd", "owner_cost_budget_microusd"):
        if field_name in authority:
            value = authority[field_name]
            found = True
            break
    if not found and isinstance(authority.get("budget"), dict):
        budget = authority["budget"]
        for field_name in ("microusd", "max_microusd", "amount_microusd"):
            if field_name in budget:
                value = budget[field_name]
                found = True
                break
    if not found or value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None



def _workflow_canonical_plan_revision(goal: Any, *, current_goal_revision: int) -> int | None:
    """Resolve the plan revision from canonical goal/plan state.

    Goal currently stores its criterion and plan under the same compare-and-set
    revision.  A future dedicated plan record may expose ``plan_revision``;
    until then, the goal revision is the authoritative plan revision.  Caller
    context is never used as a source of truth here.
    """
    explicit_revision = getattr(goal, "plan_revision", None)
    if explicit_revision is not None:
        return _positive_json_integer(explicit_revision)
    return _positive_json_integer(current_goal_revision)



async def _workflow_current_goal_binding_detail(run: dict[str, Any]) -> str | None:
    """Check a typed workflow identity against current canonical goal state."""
    goal_id = str(run.get("goal_id") or "").strip()
    criterion_id = str(run.get("criterion_id") or "").strip()
    expected_revision = _positive_json_integer(run.get("goal_revision"))
    expected_plan_revision = _positive_json_integer(run.get("plan_revision"))
    if expected_revision is None or expected_plan_revision is None:
        return "workflow_identity_binding_missing"
    if not goal_id or not criterion_id:
        return "workflow_identity_binding_missing"
    try:
        goal = await goal_repository.get(goal_id)
    except Exception:
        logger.exception("Canonical goal lookup failed before workflow recovery")
        return "workflow_goal_unavailable"
    if goal is None or str(getattr(goal, "id", goal_id) or "").strip() != goal_id:
        return "workflow_goal_unavailable"
    current_revision = _positive_json_integer(getattr(goal, "revision", None))
    if current_revision is None:
        return "workflow_goal_unavailable"
    if current_revision != expected_revision:
        return "stale_goal_revision"

    criterion = deserialize_success_criterion(goal)
    if criterion is None:
        raw_criterion = getattr(goal, "success_criterion", None)
        if isinstance(raw_criterion, dict):
            criterion_id_value = raw_criterion.get("criterion_id") or raw_criterion.get("id")
        else:
            criterion_id_value = getattr(raw_criterion, "criterion_id", None)
    else:
        criterion_id_value = criterion.criterion_id
    if str(criterion_id_value or "").strip() != criterion_id:
        return "workflow_criterion_stale"

    current_plan_revision = _workflow_canonical_plan_revision(
        goal,
        current_goal_revision=current_revision,
    )
    if current_plan_revision is None or current_plan_revision != expected_plan_revision:
        return "workflow_plan_revision_stale"

    # A run carrying a candidate identity must still point at the durable
    # goal-loop candidate receipt for this exact canonical goal revision and
    # criterion.  Candidate ids are part of the mutation authority boundary;
    # accepting a stale id would let a run mutate the current goal after its
    # decision inputs have changed.
    if "candidate_id" in run and run.get("candidate_id") is not None:
        candidate_id = str(run.get("candidate_id") or "").strip()
        if not candidate_id:
            return "workflow_candidate_stale"
        try:
            candidate_events = await audit_repository.list_events(limit=500)
        except Exception:
            logger.exception("Canonical goal-loop candidate lookup failed before workflow recovery")
            return "workflow_candidate_unavailable"
        matching_candidates: list[dict[str, Any]] = []
        for event in candidate_events:
            if event.get("event_type") != "goal_loop_candidate":
                continue
            details = event.get("details")
            if not isinstance(details, dict):
                continue
            if (
                str(details.get("candidate_id") or "").strip() == candidate_id
                and str(details.get("goal_id") or "").strip() == goal_id
                and type(details.get("goal_revision")) is int
                and details.get("goal_revision") == expected_revision
                and str(details.get("criterion_id") or "").strip() == criterion_id
            ):
                matching_candidates.append(details)
        if len(matching_candidates) != 1:
            return "workflow_candidate_stale"
    return None



def _safe_workflow_action(value: Any) -> str:
    candidate = str(value or "").strip().lower().replace("-", "_")
    return candidate if candidate in _WORKFLOW_CONTROL_ACTIONS else "unsupported"



def _safe_workflow_refusal_detail(value: Any, *, fallback: str = "workflow_control_refused") -> str:
    candidate = str(value or "").strip()
    if candidate in _WORKFLOW_SAFE_REFUSAL_CODES:
        return candidate
    if candidate.startswith("workflow_replay_blocked:"):
        reason = candidate.partition(":")[2]
        if reason in _WORKFLOW_REPLAY_BLOCK_REASONS:
            return candidate
    return fallback



def _workflow_replay_block_detail(reason: Any) -> str:
    safe_reason = str(reason or "").strip()
    if safe_reason not in _WORKFLOW_REPLAY_BLOCK_REASONS:
        safe_reason = "workflow_replay_blocked"
        return safe_reason
    return f"workflow_replay_blocked:{safe_reason}"



def _safe_workflow_http_detail(status_code: int, *, fallback: str = "workflow_control_refused") -> str:
    if status_code == 404:
        return "workflow_checkpoint_not_found"
    if status_code == 409:
        return "workflow_recovery_blocked"
    if status_code == 423:
        return "workflow_control_lease_blocked"
    return fallback



def _safe_workflow_receipt(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    status = str(value.get("status") or "unavailable")
    if status not in {"acquired", "blocked", "ready", "recorded", "deduped", "accepted"}:
        status = "unavailable"
    receipt: dict[str, Any] = {"status": status}
    action = _safe_workflow_action(value.get("action"))
    if action != "unsupported":
        receipt["action"] = action
    target = value.get("target")
    if target is not None:
        safe_target = _safe_operator_recovery_target(str(target))
        receipt["target"] = safe_target["target"]
        receipt["target_digest"] = safe_target["target_digest"]
    for field_name in ("external_action_allowed", "enabled", "requires_fresh_run", "operator_visible"):
        if field_name in value:
            receipt[field_name] = bool(value[field_name])
    for field_name in ("expected_revision", "actual_revision", "revision"):
        if value.get(field_name) is not None:
            try:
                receipt[field_name] = int(value[field_name])
            except (TypeError, ValueError):
                pass
    owner = value.get("owner") or value.get("lease_owner")
    if owner:
        receipt["owner_digest"] = _workflow_identity_digest(str(owner))
    lease_id = value.get("lease_id")
    if lease_id:
        receipt["lease_id_digest"] = _workflow_identity_digest(str(lease_id))
    elif value.get("lease_id_digest"):
        receipt["lease_id_digest"] = str(value["lease_id_digest"])
    transition_key = value.get("transition_key")
    if transition_key:
        receipt["transition_key_digest"] = _workflow_identity_digest(str(transition_key))
    if value.get("transition_revision") is not None:
        try:
            receipt["transition_revision"] = int(value["transition_revision"])
        except (TypeError, ValueError):
            pass
    if value.get("fence_binding"):
        receipt["fence_binding"] = _safe_workflow_token(
            value.get("fence_binding"), fallback="fence_bound"
        )
    revision_value = value.get("actual_revision", value.get("revision"))
    if revision_value is not None:
        receipt["revision_digest"] = _workflow_identity_digest(str(revision_value))
    blocked_reason = value.get("blocked_reason")
    if blocked_reason:
        receipt["blocked_reason"] = _safe_workflow_refusal_detail(
            blocked_reason,
            fallback="workflow_control_refused",
        )
    return receipt



def _safe_workflow_identity(value: Any, *, fallback: str = "workflow") -> str:
    candidate = str(value or "").strip()
    return _safe_workflow_token(candidate, fallback=f"{fallback}:{_workflow_identity_digest(candidate)}")



def _safe_workflow_artifact_projection(value: Any) -> dict[str, Any]:
    """Project only managed artifact identity, digest, and logical path."""
    if not isinstance(value, dict):
        return {"artifact_paths": [], "artifact_registry": []}

    raw_registry = value.get("artifact_registry")
    raw_paths = value.get("artifact_paths")
    candidates: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_registry, list):
        for item in raw_registry:
            if not isinstance(item, dict):
                continue
            path = _safe_workflow_artifact_path(item.get("file_path") or item.get("path"))
            if path is not None:
                candidates.append((path, item))
    # Typed durable runs persist artifact receipts directly on the canonical
    # job row.  Keep those receipts as the source of the artifact registry so
    # a child run can be inspected from a board result reference without
    # requiring a legacy audit event or a fabricated parent registry.
    raw_artifacts = value.get("artifacts")
    if not isinstance(raw_artifacts, list):
        raw_artifacts = value.get("artifact_receipts")
    if isinstance(raw_artifacts, list):
        for item in raw_artifacts:
            if not isinstance(item, dict):
                continue
            path = _safe_workflow_artifact_path(item.get("file_path") or item.get("path"))
            if path is not None:
                candidates.append((path, item))

    # The board's registered capability settles its parent with an
    # independent readback receipt.  When that receipt carries the child
    # artifact identity, expose the same bounded artifact handle on the
    # parent projection.  Only the canonical workspace path, identifier, and
    # digest are eligible; receipt details remain private.
    raw_effects = value.get("effects")
    if not isinstance(raw_effects, list):
        raw_effects = value.get("effect_receipts")
    if isinstance(raw_effects, list):
        for item in raw_effects:
            if not isinstance(item, dict):
                continue
            if item.get("receipt_kind") != "readback" or item.get("effect_type") != "board_child_readback":
                continue
            details = _raw if isinstance(_raw := item.get("details"), dict) else {}
            artifact_id = _safe_workflow_artifact_id(details.get("artifact_id"))
            path = _safe_workflow_artifact_path(item.get("target_path"))
            if artifact_id is None or path is None:
                continue
            candidates.append(
                (
                    path,
                    {
                        "artifact_id": artifact_id,
                        "file_path": path,
                        "content_sha256": item.get("content_sha256") or item.get("target_digest"),
                    },
                )
            )

    # Bare paths are a compatibility fallback.  Add them after typed
    # registries and receipts so an explicit artifact ID and digest win when
    # several sources describe the same path.
    if isinstance(raw_paths, list):
        for raw_path in raw_paths:
            path = _safe_workflow_artifact_path(raw_path)
            if path is not None:
                candidates.append((path, {}))

    workflow_name = _safe_workflow_token(value.get("workflow_name"), fallback="workflow")
    run_identity = _safe_workflow_identity(value.get("run_identity") or value.get("id"))
    safe_registry: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for path, source in candidates:
        if path in seen_paths:
            continue
        seen_paths.add(path)
        digest = None
        for field_name in ("content_sha256", "artifact_digest", "digest"):
            digest = _safe_workflow_artifact_digest(source.get(field_name))
            if digest is not None:
                break
        artifact_id = _safe_workflow_artifact_id(source.get("artifact_id"))
        if artifact_id is None:
            artifact_id = artifact_id_for(
                file_path=path,
                artifact_type="workspace_file",
                producer=f"workflow:{workflow_name}",
                run_id=run_identity,
                content_sha256=digest,
            )
        safe_registry.append(
            {
                "artifact_id": artifact_id,
                "file_path": path,
                "content_sha256": digest,
            }
        )
    return {
        "artifact_paths": [record["file_path"] for record in safe_registry],
        "artifact_registry": safe_registry,
    }



def _is_typed_workflow_run(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    try:
        return int(value.get("record_schema_version") or 0) >= 2
    except (TypeError, ValueError, OverflowError):
        return False



def _canonical_lease_projection(value: dict[str, Any]) -> dict[str, Any]:
    raw_lease = value.get("lease")
    if isinstance(raw_lease, dict):
        lease = dict(raw_lease)
    else:
        lease = {
            "owner": value.get("lease_owner"),
            "expires_at": value.get("lease_expires_at"),
            "fencing_token": value.get("fencing_token"),
        }
    try:
        if lease.get("fencing_token") is not None:
            lease["fencing_token"] = int(lease["fencing_token"])
    except (TypeError, ValueError, OverflowError):
        lease["fencing_token"] = 0
    return lease



def _safe_canonical_receipt_projection(
    receipts: Any,
    *,
    kind: str,
) -> list[dict[str, Any]]:
    """Expose bounded typed receipt structure without payload or secret text."""
    if not isinstance(receipts, list):
        return []
    safe: list[dict[str, Any]] = []
    for item in receipts[-100:]:
        if not isinstance(item, dict):
            continue
        receipt: dict[str, Any] = {"kind": kind}
        for field_name in (
            "status",
            "receipt_kind",
            "effect_type",
            "artifact_type",
            "safe",
            "reconciled",
            "reconciliation_status",
            "exists",
            "operator_visible",
        ):
            if field_name in item and isinstance(item[field_name], (str, bool)):
                receipt[field_name] = item[field_name]
        for field_name in ("recorded_at", "observed_at", "recorded_at"):
            if isinstance(item.get(field_name), str):
                receipt[field_name] = item[field_name]
        for field_name in ("fencing_token", "size_bytes"):
            if item.get(field_name) is not None:
                try:
                    receipt[field_name] = max(0, int(item[field_name]))
                except (TypeError, ValueError, OverflowError):
                    continue
        for field_name in ("checkpoint_id", "artifact_id", "effect_id"):
            if item.get(field_name):
                receipt[f"{field_name}_digest"] = _workflow_identity_digest(str(item[field_name]))
        for field_name in ("state_digest", "content_sha256", "target_digest", "readback_digest"):
            digest = _safe_workflow_artifact_digest(item.get(field_name))
            if digest is not None:
                receipt[field_name] = digest
        if kind == "artifact" and isinstance(item.get("file_path"), str):
            path = _safe_workflow_artifact_path(item["file_path"])
            if path is not None:
                receipt["file_path"] = path
        if kind == "effect":
            target_path = _safe_workflow_artifact_path(item.get("target_path"))
            if target_path is not None:
                receipt["target_path"] = target_path
            details = _raw if isinstance(_raw := item.get("details"), dict) else {}
            child_job_id = _safe_workflow_token(details.get("child_job_id"), fallback="")
            if child_job_id:
                receipt["child_job_id"] = child_job_id
            artifact_id = _safe_workflow_artifact_id(details.get("artifact_id"))
            if artifact_id is not None:
                receipt["artifact_id"] = artifact_id
            if item.get("learning") == "no_learning" or details.get("learning") == "no_learning":
                receipt["learning"] = "no_learning"
        safe.append(receipt)
    return safe



def _canonical_workflow_projection_input(value: Any) -> dict[str, Any] | None:
    """Adapt a typed job readback to the existing cockpit projection shape."""
    if not _is_typed_workflow_run(value):
        return value if isinstance(value, dict) else None
    raw = dict(value)
    raw_owner = raw.get("owner")
    owner = raw_owner if isinstance(raw_owner, dict) else {
        "kind": raw.get("owner_kind"),
        "principal_id": raw.get("owner_principal_id"),
        "service_id": raw.get("service_id"),
    }
    lease = _canonical_lease_projection(raw)
    try:
        current_fence = int(lease.get("fencing_token") or 0)
        lease_job_id = str(raw.get("job_id") or raw.get("run_identity") or "")
        lease = {
            **lease,
            "lease_id": durable_lease_id(
                lease_job_id,
                current_fence,
            ),
            "revision": int(raw.get("revision") or 0),
        }
    except (TypeError, ValueError, OverflowError):
        # The typed repository validates job identity/fence before exposing a
        # row. Preserve malformed data so recovery rejects it explicitly
        # rather than inventing an alternate lease identity.
        lease = {**lease, "lease_id": None, "revision": None}
    checkpoints = raw.get("checkpoints")
    if not isinstance(checkpoints, list):
        checkpoints = raw.get("checkpoint_receipts")
    checkpoints = _raw if isinstance(_raw := checkpoints, list) else []
    artifacts = raw.get("artifacts")
    if not isinstance(artifacts, list):
        artifacts = raw.get("artifact_receipts")
    artifacts = _raw if isinstance(_raw := artifacts, list) else []
    effects = raw.get("effects")
    if not isinstance(effects, list):
        effects = raw.get("effect_receipts")
    effects = _raw if isinstance(_raw := effects, list) else []
    checkpoint_context: dict[str, Any] = {}
    step_records: list[dict[str, Any]] = []
    artifact_paths: list[str] = []
    continued_error_steps: list[str] = []
    for receipt in checkpoints[-100:]:
        if not isinstance(receipt, dict):
            continue
        payload = _raw if isinstance(_raw := receipt.get("payload"), dict) else {}
        step_id = str(payload.get("step_id") or receipt.get("checkpoint_id") or "").strip()
        if step_id.startswith("step:"):
            step_id = step_id[5:]
        state = payload.get("state")
        if isinstance(state, dict):
            checkpoint_context[step_id] = state
        if not step_id:
            continue
        raw_status = str(payload.get("status") or receipt.get("status") or "unknown")
        paths = _raw if isinstance(_raw := payload.get("artifact_paths"), list) else []
        paths = [path for path in paths if isinstance(path, str) and path.strip()]
        for path in paths:
            if path not in artifact_paths:
                artifact_paths.append(path)
        step = {
            "id": step_id,
            "index": _safe_workflow_count(payload.get("step_index")) or len(step_records) + 1,
            "tool": str(payload.get("tool") or "workflow_step"),
            "status": raw_status,
            "arguments": state.get("arguments", {}) if isinstance(state, dict) else {},
            "result": state.get("result") if isinstance(state, dict) else None,
            "artifact_paths": paths,
            "result_summary": payload.get("result_summary"),
            "error_kind": payload.get("error_kind"),
            "error_summary": payload.get("error_summary"),
        }
        step_records.append(step)
        if raw_status in {"failed", "continued_error"}:
            continued_error_steps.append(step_id)
    for receipt in artifacts:
        if isinstance(receipt, dict):
            path = receipt.get("file_path")
            if isinstance(path, str) and path.strip() and path not in artifact_paths:
                artifact_paths.append(path)
    updated_at = raw.get("updated_at") or raw.get("started_at")
    started_at = raw.get("started_at") or updated_at
    status = str(raw.get("status") or "unknown")
    authority = raw.get("declared_authority")
    if not isinstance(authority, dict):
        authority = _raw if isinstance(_raw := raw.get("approval_context"), dict) else {}
    conversation_id = (
        raw.get("conversation_id")
        if raw.get("conversation_id") is not None
        else authority.get("conversation_id")
        or authority.get("approval_conversation_id")
        or raw.get("session_id")
    )
    operator_session_id = (
        raw.get("operator_session_id")
        if raw.get("operator_session_id") is not None
        else authority.get("operator_session_id")
        or authority.get("approval_owner_operator_session_id")
        or authority.get("approval_owner_auth_session_id")
    )
    typed_receipts = {
        "checkpoints": _safe_canonical_receipt_projection(checkpoints, kind="checkpoint"),
        "artifacts": _safe_canonical_receipt_projection(artifacts, kind="artifact"),
        "effects": _safe_canonical_receipt_projection(effects, kind="effect"),
    }
    raw_pending_approvals = raw.get("pending_approvals")
    pending_approvals = (
        [
            {
                key: item.get(key)
                for key in (
                    "id",
                    "workflow_run_identity",
                    "run_identity",
                    "job_id",
                    "tool_name",
                    "workflow_name",
                    "session_id",
                    "conversation_id",
                    "approval_conversation_id",
                    "operator_session_id",
                    "approval_owner_operator_session_id",
                    "owner_kind",
                    "approval_owner_kind",
                    "owner_principal_id",
                    "approval_owner_principal_id",
                    "goal_id",
                    "criterion_id",
                    "goal_revision",
                    "plan_revision",
                    "candidate_id",
                    "status",
                    "risk_level",
                    "summary",
                    "action",
                    "expires_at",
                    "approval_expires_at",
                )
                if item.get(key) is not None
            }
            for item in raw_pending_approvals
            if isinstance(item, dict)
        ]
        if isinstance(raw_pending_approvals, list)
        else []
    )
    pending_ids = [
        str(item.get("id") or item.get("approval_id") or "").strip()
        for item in pending_approvals
        if str(item.get("id") or item.get("approval_id") or "").strip()
    ]
    raw_arguments = _raw if isinstance(_raw := raw.get("arguments"), dict) else {}
    return {
        **raw,
        "id": raw.get("id") or raw.get("job_id") or raw.get("run_identity"),
        "run_identity": raw.get("run_identity") or raw.get("job_id"),
        "root_run_identity": raw.get("root_run_identity") or raw.get("run_identity") or raw.get("job_id"),
        "parent_run_identity": raw.get("parent_run_identity") or raw.get("parent_job_id"),
        "workflow_name": raw.get("workflow_name") or raw.get("job_kind") or "workflow",
        "tool_name": raw.get("tool_name") or raw.get("job_kind") or "workflow",
        "owner_kind": owner.get("kind"),
        "owner_principal_id": owner.get("principal_id"),
        "service_id": owner.get("service_id"),
        "conversation_id": conversation_id,
        "operator_session_id": operator_session_id,
        "goal_id": raw.get("goal_id") if raw.get("goal_id") is not None else authority.get("goal_id"),
        "criterion_id": raw.get("criterion_id") if raw.get("criterion_id") is not None else authority.get("criterion_id"),
        "goal_revision": raw.get("goal_revision") if raw.get("goal_revision") is not None else authority.get("goal_revision"),
        "plan_revision": raw.get("plan_revision") if raw.get("plan_revision") is not None else authority.get("plan_revision"),
        "candidate_id": raw.get("candidate_id") if raw.get("candidate_id") is not None else authority.get("candidate_id"),
        "status": status,
        "summary": f"Workflow {raw.get('workflow_name') or raw.get('job_kind') or 'workflow'} {status}",
        "started_at": started_at,
        "updated_at": updated_at,
        "finished_at": raw.get("finished_at"),
        "lease": lease,
        "lease_owner": lease.get("owner"),
        "lease_expires_at": lease.get("expires_at"),
        "fencing_token": lease.get("fencing_token"),
        "checkpoint_context": checkpoint_context,
        "checkpoint_context_available": bool(checkpoint_context),
        "step_records": step_records,
        "checkpoint_step_ids": [step["id"] for step in step_records],
        "last_completed_step_id": step_records[-1]["id"] if step_records else None,
        "artifact_paths": artifact_paths,
        "continued_error_steps": continued_error_steps,
        "arguments": raw_arguments,
        "approval_context": authority,
        "pending_approvals": pending_approvals,
        "pending_approval_count": len(pending_approvals) if pending_approvals else (1 if status == "awaiting_approval" else 0),
        "pending_approval_ids": pending_ids,
        "availability": "durable",
        "state_source": "durable_workflow_state",
        "typed_receipts": typed_receipts,
        "replay_inputs": raw_arguments,
        "replay_allowed": bool(checkpoint_context) and status not in {"succeeded", "degraded", "cancelled"},
        "replay_block_reason": None,
        "metadata": {
            "durable_job": {
                "goal_id": raw.get("goal_id"),
                "criterion_id": raw.get("criterion_id") if raw.get("criterion_id") is not None else authority.get("criterion_id"),
                "goal_revision": raw.get("goal_revision"),
                "plan_revision": raw.get("plan_revision"),
                "candidate_id": raw.get("candidate_id"),
                "dependencies": raw.get("dependencies", []),
                "deadline_at": raw.get("deadline_at"),
                "revision": raw.get("revision"),
                "lease": lease,
                "parent_job_id": raw.get("parent_job_id"),
                "parent_fencing_token": raw.get("parent_fencing_token"),
                "conversation_id": conversation_id,
                "operator_session_id": operator_session_id,
            }
        },
    }



def _safe_workflow_action_handle(
    value: Any,
    *,
    action: str = "resume",
    step_id: Any = None,
) -> dict[str, Any]:
    source = _as_record(value)
    raw_step_id = step_id if step_id is not None else source.get("resume_from_step")
    parent_revision = source.get("parent_revision")
    orchestration = _as_record(source.get("orchestration_v2"))
    if not orchestration:
        orchestration = _as_record(_as_record(source.get("metadata")).get("orchestration_v2"))
    if parent_revision is None:
        parent_revision = orchestration.get("revision")
    try:
        parent_revision = int(parent_revision) if parent_revision is not None else None
    except (TypeError, ValueError):
        parent_revision = None
    lease_id = source.get("parent_lease_id")
    if not lease_id:
        lease_id = _as_record(orchestration.get("lease")).get("lease_id")
    handle: dict[str, Any] = {
        "kind": "workflow_control",
        "action": _safe_workflow_action(action),
        # The handle is posted to the route for the run that emitted it.  A
        # parent identity is lineage metadata, never the route authority; a
        # branch child must therefore carry its own identity here.
        "run_identity": _safe_workflow_identity(
            source.get("run_identity")
            or source.get("source_run_identity")
            or source.get("id")
        ),
        "step_id": _safe_workflow_step_id(raw_step_id) if raw_step_id else None,
        "thread_id": _safe_workflow_token(source.get("thread_id") or source.get("session_id"), fallback=""),
        "requires_live_control": True,
        "draft_available": bool(source.get("draft") or source.get("draft_available")),
    }
    if parent_revision is not None:
        handle["parent_revision"] = parent_revision
        handle["parent_revision_digest"] = _workflow_identity_digest(str(parent_revision))
    if lease_id:
        handle["parent_lease_id_digest"] = _workflow_identity_digest(str(lease_id))
    return handle



def _safe_workflow_step_record(value: Any, run: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    raw_step_id = str(value.get("id") or "").strip()
    if not raw_step_id:
        return None
    safe_actions: list[dict[str, Any]] = []
    for action in value.get("recovery_actions") or []:
        if not isinstance(action, dict):
            continue
        action_type = _safe_workflow_token(action.get("type"), fallback="review")
        safe_action = {
            "type": action_type,
            "label": _safe_workflow_token(action.get("label"), fallback="Review step"),
            "step_id": _safe_workflow_step_id(raw_step_id),
            "requires_live_control": action_type in {"resume", "retry", "repair", "branch", "replay"},
        }
        if action.get("mode"):
            safe_action["mode"] = _safe_workflow_token(action.get("mode"), fallback="balanced")
        safe_actions.append(safe_action)
    return {
        "id": _safe_workflow_step_id(raw_step_id),
        "index": _safe_workflow_count(value.get("index")),
        "tool": _safe_workflow_token(value.get("tool"), fallback="workflow_step"),
        "status": _safe_workflow_token(value.get("status"), fallback="unknown"),
        "argument_key_count": len(value.get("arguments") or {}) if isinstance(value.get("arguments"), dict) else 0,
        "artifact_count": len(value.get("artifact_paths") or []) if isinstance(value.get("artifact_paths"), list) else 0,
        "recovery_actions": safe_actions,
        "recovery_action_count": len(safe_actions),
        "is_recoverable": bool(value.get("is_recoverable") or safe_actions),
        "started_at": value.get("started_at") if isinstance(value.get("started_at"), str) else None,
        "completed_at": value.get("completed_at") if isinstance(value.get("completed_at"), str) else None,
    }



def _safe_workflow_resume_plan(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    raw_action = "retry" if str(value.get("branch_kind") or "") == "retry_failed_step" else "resume"
    raw_inputs = value.get("replay_inputs")
    if not isinstance(raw_inputs, dict):
        raw_inputs = {}
    plan: dict[str, Any] = {
        "source_run_identity": _safe_workflow_identity(value.get("source_run_identity")),
        "parent_run_identity": _safe_workflow_identity(value.get("parent_run_identity")),
        "root_run_identity": _safe_workflow_identity(value.get("root_run_identity")),
        "parent_fencing_token": _safe_workflow_count(value.get("parent_fencing_token"))
        if value.get("parent_fencing_token") is not None
        else None,
        "thread_id": _safe_workflow_token(value.get("thread_id"), fallback="") or None,
        "branch_kind": _safe_workflow_token(value.get("branch_kind"), fallback="recovery"),
        "resume_from_step": _safe_workflow_step_id(value.get("resume_from_step"))
        if value.get("resume_from_step")
        else None,
        "resume_checkpoint_label": _safe_workflow_token(
            value.get("resume_checkpoint_label"), fallback="checkpoint"
        ) if value.get("resume_checkpoint_label") else None,
        "replay_allowed": bool(value.get("replay_allowed")),
        "replay_block_reason": _safe_workflow_refusal_detail(
            value.get("replay_block_reason"), fallback="workflow_replay_blocked"
        ) if value.get("replay_block_reason") else None,
        "requires_manual_execution": bool(value.get("requires_manual_execution", True)),
        "draft_available": bool(value.get("draft")),
        # Drafts contain workflow arguments and control identities.  Keep the
        # cockpit contract stable with explicit redaction and an opaque action
        # handle that routes back through the authenticated control endpoint.
        "draft": None,
        "replay_draft": None,
        "retry_from_step_draft": None,
        "replay_inputs": {
            "redacted": True,
            "argument_keys": sorted(str(key) for key in raw_inputs.keys()),
            "requires_live_control": True,
        },
        "continue_message": (
            "Use the live workflow recovery controls to continue this run."
            if value.get("draft") or value.get("continue_message")
            else None
        ),
        "action_handle": _safe_workflow_action_handle(
            value,
            action=raw_action,
            step_id=value.get("resume_from_step"),
        ),
    }
    candidates = value.get("checkpoint_candidates")
    if isinstance(candidates, list):
        safe_candidates: list[dict[str, Any]] = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            safe_candidates.append({
                "step_id": _safe_workflow_step_id(candidate.get("step_id")),
                "label": _safe_workflow_token(candidate.get("label"), fallback="checkpoint"),
                "kind": _safe_workflow_token(candidate.get("kind"), fallback="checkpoint"),
                "status": _safe_workflow_token(candidate.get("status"), fallback="unknown"),
                "resume_supported": bool(candidate.get("resume_supported")),
                "resume_draft": None,
                "continue_message": None,
                "action_handle": _safe_workflow_action_handle(
                    value,
                    action=(
                        "retry"
                        if str(candidate.get("kind") or "") == "retry_failed_step"
                        else "branch"
                        if str(candidate.get("kind") or "") in {"branch", "branch_from_checkpoint"}
                        else "resume"
                    ),
                    step_id=candidate.get("step_id"),
                ),
            })
        plan["checkpoint_candidates"] = safe_candidates
    return plan



def _safe_workflow_run_projection(value: Any) -> dict[str, Any] | None:
    value = _canonical_workflow_projection_input(value)
    if not isinstance(value, dict):
        return None
    workflow_name = _safe_workflow_token(value.get("workflow_name"), fallback="workflow")
    status = _safe_workflow_token(value.get("status"), fallback="unknown")
    raw_steps = _raw if isinstance(_raw := value.get("step_records"), list) else []
    safe_steps = [
        safe_step
        for step in raw_steps
        if (safe_step := _safe_workflow_step_record(step, value)) is not None
    ]
    raw_candidates = _raw if isinstance(_raw := value.get("checkpoint_candidates"), list) else []
    raw_inputs = value.get("replay_inputs")
    if not isinstance(raw_inputs, dict):
        raw_inputs = _raw if isinstance(_raw := value.get("arguments"), dict) else {}
    artifact_projection = _safe_workflow_artifact_projection(value)
    replay_allowed = bool(value.get("replay_allowed", True))
    replay_block_reason = (
        _safe_workflow_refusal_detail(value.get("replay_block_reason"), fallback="workflow_replay_blocked")
        if value.get("replay_block_reason")
        else None
    )
    raw_resume_step = value.get("resume_from_step") or value.get("last_completed_step_id")
    action_kind = "retry" if value.get("continued_error_steps") else "resume"
    projection: dict[str, Any] = {
        "id": _safe_workflow_identity(value.get("id") or value.get("run_identity")),
        "run_identity": _safe_workflow_identity(value.get("run_identity") or value.get("id")),
        "workflow_name": workflow_name,
        "tool_name": _safe_workflow_token(value.get("tool_name"), fallback="workflow_tool"),
        "status": status,
        "availability": _safe_workflow_token(value.get("availability"), fallback="unknown"),
        "summary": f"Workflow {workflow_name} {status}",
        "session_id": _safe_workflow_token(value.get("session_id"), fallback="") or None,
        "goal_id": _safe_workflow_token(value.get("goal_id"), fallback="") or None,
        "goal_revision": _safe_workflow_count(value.get("goal_revision")) if value.get("goal_revision") is not None else None,
        "criterion_id": _safe_workflow_token(value.get("criterion_id"), fallback="") or None,
        "plan_revision": _safe_workflow_count(value.get("plan_revision")) if value.get("plan_revision") is not None else None,
        "candidate_id": _safe_workflow_token(value.get("candidate_id"), fallback="") or None,
        "record_schema_version": _safe_workflow_count(value.get("record_schema_version")),
        "owner_kind": _safe_workflow_token(value.get("owner_kind"), fallback="legacy"),
        "owner_principal_id_digest": (
            _workflow_identity_digest(str(value.get("owner_principal_id")))
            if value.get("owner_principal_id")
            else None
        ),
        "revision": _safe_workflow_count(value.get("revision")),
        "lease": {
            "owner_digest": _workflow_identity_digest(str(value.get("lease", {}).get("owner")))
            if isinstance(value.get("lease"), dict) and value.get("lease", {}).get("owner")
            else None,
            "lease_id_digest": _workflow_identity_digest(str(value.get("lease", {}).get("lease_id")))
            if isinstance(value.get("lease"), dict) and value.get("lease", {}).get("lease_id")
            else None,
            "expires_at": value.get("lease", {}).get("expires_at")
            if isinstance(value.get("lease"), dict) and isinstance(value.get("lease", {}).get("expires_at"), str)
            else None,
            "fencing_token": _safe_workflow_count(value.get("lease", {}).get("fencing_token"))
            if isinstance(value.get("lease"), dict)
            else 0,
            "revision": _safe_workflow_count(value.get("lease", {}).get("revision"))
            if isinstance(value.get("lease"), dict)
            else 0,
        },
        "parent_job_id_digest": (
            _workflow_identity_digest(str(value.get("parent_job_id")))
            if value.get("parent_job_id")
            else None
        ),
        "parent_fencing_token": _safe_workflow_count(value.get("parent_fencing_token"))
        if value.get("parent_fencing_token") is not None
        else None,
        "thread_id": _safe_workflow_token(value.get("thread_id") or value.get("session_id"), fallback="") or None,
        "thread_label": _safe_workflow_token(value.get("thread_label"), fallback="workflow thread")
        if value.get("thread_label")
        else None,
        "thread_source": _safe_workflow_token(value.get("thread_source"), fallback="session"),
        # Preserve branch grouping for Cockpit while keeping lineage values in
        # the same opaque identity form as the control handle.
        "root_run_identity": (
            _safe_workflow_identity(value.get("root_run_identity"))
            if value.get("root_run_identity")
            else None
        ),
        "parent_run_identity": (
            _safe_workflow_identity(value.get("parent_run_identity"))
            if value.get("parent_run_identity")
            else None
        ),
        "branch_kind": (
            _safe_workflow_token(value.get("branch_kind"), fallback="branch")
            if value.get("branch_kind")
            else None
        ),
        "branch_depth": _safe_workflow_count(value.get("branch_depth")),
        "is_branch_run": bool(value.get("parent_run_identity")),
        "continue_message": (
            "Use the live workflow recovery controls to continue this run."
            if value.get("thread_continue_message")
            or value.get("approval_recovery_message")
            or value.get("replay_draft")
            or value.get("retry_from_step_draft")
            else None
        ),
        # Operator orchestration derives this surface through
        # workflow_surface_continue_message(), so retain only the generic
        # safe message rather than the raw continuation text.
        "thread_continue_message": (
            "Use the live workflow recovery controls to continue this run."
            if value.get("thread_continue_message")
            or value.get("approval_recovery_message")
            or value.get("replay_draft")
            or value.get("retry_from_step_draft")
            else None
        ),
        "approval_recovery_message": None,
        "started_at": value.get("started_at") if isinstance(value.get("started_at"), str) else None,
        "updated_at": value.get("updated_at") if isinstance(value.get("updated_at"), str) else None,
        "finished_at": value.get("finished_at") if isinstance(value.get("finished_at"), str) else None,
        "pending_approval_count": _safe_workflow_count(value.get("pending_approval_count")),
        "checkpoint_context_available": bool(value.get("checkpoint_context_available")),
        "artifact_count": len(artifact_projection["artifact_paths"]),
        "artifact_paths": artifact_projection["artifact_paths"],
        "artifact_registry": artifact_projection["artifact_registry"],
        "step_count": len(raw_steps),
        "step_tools": [
            _safe_workflow_token(tool, fallback="workflow_step")
            for tool in value.get("step_tools") or []
            if isinstance(tool, str)
        ],
        "continued_error_steps": [
            _safe_workflow_step_id(step_id)
            for step_id in value.get("continued_error_steps") or []
            if isinstance(step_id, str) and step_id.strip()
        ],
        "failed_step_count": len(value.get("continued_error_steps") or [])
        if isinstance(value.get("continued_error_steps"), list)
        else 0,
        "step_records": safe_steps,
        "checkpoint_candidates": [
            safe_candidate
            for candidate in raw_candidates
            if isinstance(candidate, dict)
            for safe_candidate in [{
                "step_id": _safe_workflow_step_id(candidate.get("step_id")),
                "label": _safe_workflow_token(candidate.get("label"), fallback="checkpoint"),
                "kind": _safe_workflow_token(candidate.get("kind"), fallback="checkpoint"),
                "status": _safe_workflow_token(candidate.get("status"), fallback="unknown"),
                "resume_supported": bool(candidate.get("resume_supported")),
                "resume_draft": None,
                "action_handle": _safe_workflow_action_handle(
                    value,
                    action=(
                        "retry"
                        if str(candidate.get("kind") or "") == "retry_failed_step"
                        else "branch"
                        if str(candidate.get("kind") or "") in {"branch", "branch_from_checkpoint"}
                        else "resume"
                    ),
                    step_id=candidate.get("step_id"),
                ),
            }]
        ],
        "checkpoint_candidate_count": len(raw_candidates),
        "replay_allowed": replay_allowed,
        "replay_block_reason": replay_block_reason,
        "replay_draft": None,
        "retry_from_step_draft": None,
        "replay_inputs": {
            "redacted": True,
            "argument_keys": sorted(str(key) for key in raw_inputs.keys()),
            "requires_live_control": True,
        },
        "retry_from_step_available": bool(value.get("retry_from_step_draft")),
        "replay_recommended_actions": [
            {
                "type": _safe_workflow_token(action.get("type"), fallback="review"),
                "label": _safe_workflow_token(action.get("label"), fallback="Review workflow"),
                "requires_live_control": True,
            }
            for action in value.get("replay_recommended_actions") or []
            if isinstance(action, dict)
        ],
        "resume_from_step": _safe_workflow_step_id(raw_resume_step) if raw_resume_step else None,
        "resume_checkpoint_label": _safe_workflow_token(value.get("resume_checkpoint_label"), fallback="checkpoint")
        if value.get("resume_checkpoint_label")
        else None,
        "recovery_action": _safe_workflow_action_handle(
            value,
            action=action_kind,
            step_id=raw_resume_step,
        ),
        "trust_boundary": {
            "status": _safe_workflow_token(
                _as_record(value.get("trust_boundary")).get("status"), fallback="unknown"
            ),
            "blocked": bool(_as_record(value.get("trust_boundary")).get("blocked")),
            "reason": _safe_workflow_refusal_detail(
                _as_record(value.get("trust_boundary")).get("reason"), fallback="workflow_replay_blocked"
            ) if _as_record(value.get("trust_boundary")).get("reason") else None,
        },
    }
    if isinstance(value.get("typed_receipts"), dict):
        projection["durable_receipts"] = value["typed_receipts"]
        projection["checkpoint_receipts"] = value["typed_receipts"].get("checkpoints", [])
        projection["artifact_receipts"] = value["typed_receipts"].get("artifacts", [])
        projection["effect_receipts"] = value["typed_receipts"].get("effects", [])
    projection["action_handle"] = projection["recovery_action"]
    plan = _safe_workflow_resume_plan(value.get("resume_plan"))
    if plan is not None:
        projection["resume_plan"] = plan
    return projection



async def _record_workflow_route_receipt(
    *,
    event_type: str,
    session_id: str | None,
    run_identity: str,
    action: str,
    status_code: int,
    detail: str,
    workflow_name: Any = None,
    step_id: Any = None,
) -> None:
    from src.api import workflows as _wf
    safe_workflow_name = _safe_workflow_token(workflow_name, fallback="workflow")
    await audit_repository.log_event(
        session_id=session_id if isinstance(session_id, str) else None,
        actor="operator",
        event_type=event_type,
        tool_name=safe_workflow_name,
        risk_level="medium",
        policy_mode=_wf.get_current_tool_policy_mode(),
        summary="Workflow operator route refused",
        details={
            "run_identity_digest": _workflow_identity_digest(run_identity),
            "workflow_name": safe_workflow_name,
            "action": _safe_workflow_action(action),
            "step_id": _safe_workflow_step_id(step_id)
            if step_id
            else None,
            "status_code": int(status_code),
            "detail": _safe_workflow_refusal_detail(detail),
            "external_action_allowed": False,
        },
    )



async def _workflow_session_fence(request: Request, revocation_scope) -> None:
    """Revalidate the current operator session around every awaited boundary."""
    from src.api import workflows as _wf
    await _wf._ensure_rest_authorized(request, revocation_scope)
    _wf.assert_runtime_not_revoked()



def _safe_markdown_filename(name: str) -> str:
    value = _WORKFLOW_FILENAME_RE.sub("-", name.strip()).strip("-_").lower()
    return f"{value or 'workflow'}.md"



def _resolve_workflow_file_name(file_name: str | None, *, default_name: str) -> str:
    if not file_name:
        return default_name
    candidate = file_name.strip()
    normalized = os.path.normpath(candidate)
    if (
        not candidate
        or os.path.isabs(candidate)
        or normalized.startswith("..")
        or os.path.basename(normalized) != normalized
    ):
        raise HTTPException(status_code=400, detail="Workflow file name must stay within the managed workspace package")
    stem, _ = os.path.splitext(normalized)
    return _safe_markdown_filename(stem or normalized)



def _ensure_workflow_manager_workspace_extensions_loaded() -> None:
    from src.api import workflows as _wf
    workflows_dir = _wf.workflow_manager._workflows_dir or os.path.join(settings.workspace_dir, "workflows")
    manifest_roots = list(_wf.workflow_manager._manifest_roots or [])
    changed = not bool(_wf.workflow_manager._workflows_dir)
    for root in default_manifest_roots_for_workspace(settings.workspace_dir):
        if root not in manifest_roots:
            manifest_roots.append(root)
            changed = True
    if changed:
        _wf.workflow_manager.init(workflows_dir, manifest_roots=manifest_roots)



def _workflow_extension_snapshot():
    return ExtensionRegistry(
        manifest_roots=default_manifest_roots_for_workspace(settings.workspace_dir),
        skill_dirs=[],
        workflow_dirs=[],
        mcp_runtime=None,
    ).snapshot()



def _workflow_surface_maps(snapshot) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    runtime_defaults_by_name: dict[str, str] = {}
    canvas_metadata_by_name: dict[str, dict[str, Any]] = {}
    for contribution in snapshot.list_contributions("workflow_runtimes"):
        if isinstance(contribution.metadata.get("registry_conflict"), dict):
            continue
        name = contribution.metadata.get("name")
        default_output_surface = contribution.metadata.get("default_output_surface")
        if (
            isinstance(name, str)
            and name.strip()
            and isinstance(default_output_surface, str)
            and default_output_surface.strip()
        ):
            runtime_defaults_by_name[name.strip()] = default_output_surface.strip()
    for contribution in snapshot.list_contributions("canvas_outputs"):
        if isinstance(contribution.metadata.get("registry_conflict"), dict):
            continue
        name = contribution.metadata.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        raw_sections = contribution.metadata.get("sections")
        raw_artifact_types = contribution.metadata.get("artifact_types")
        canvas_metadata_by_name[name.strip()] = {
            "title": str(contribution.metadata.get("title") or ""),
            "sections": [
                str(item).strip()
                for item in raw_sections
                if isinstance(item, str) and item.strip()
            ] if isinstance(raw_sections, list) else [],
            "artifact_types": [
                str(item).strip()
                for item in raw_artifact_types
                if isinstance(item, str) and item.strip()
            ] if isinstance(raw_artifact_types, list) else [],
        }
    return runtime_defaults_by_name, canvas_metadata_by_name



def _validate_workflow_content(content: str, *, path: str = "<draft>") -> dict[str, Any]:
    from src.api import workflows as _wf
    errors: list[dict[str, str]] = []
    workflow = parse_workflow_content(content, path=path, errors=errors)
    if workflow is None:
        return {
            "valid": False,
            "errors": errors,
            "workflow": None,
            "runtime_ready": False,
            "missing_tools": [],
            "missing_skills": [],
        }

    base_tools, active_skill_names, mcp_mode = _wf.get_base_tools_and_active_skills()
    available_tool_names = [tool.name for tool in base_tools]
    missing_tools = [
        tool_name for tool_name in workflow.step_tools
        if tool_name not in set(available_tool_names)
    ]
    missing_skills = [
        skill_name for skill_name in workflow.requires_skills
        if skill_name not in set(active_skill_names)
    ]
    snapshot = _workflow_extension_snapshot()
    runtime_defaults_by_name, canvas_metadata_by_name = _workflow_surface_maps(snapshot)
    available_runtime_profiles = {
        str(item.metadata.get("name"))
        for item in snapshot.list_contributions("workflow_runtimes")
        if not isinstance(item.metadata.get("registry_conflict"), dict)
        if isinstance(item.metadata.get("name"), str) and str(item.metadata.get("name")).strip()
    }
    available_output_surfaces = {
        str(item.metadata.get("name"))
        for item in snapshot.list_contributions("canvas_outputs")
        if not isinstance(item.metadata.get("registry_conflict"), dict)
        if isinstance(item.metadata.get("name"), str) and str(item.metadata.get("name")).strip()
    }
    missing_runtime_profiles = (
        [workflow.runtime_profile]
        if workflow.runtime_profile and workflow.runtime_profile not in available_runtime_profiles
        else []
    )
    declared_output_surface = workflow.output_surface
    effective_output_surface = workflow.output_surface or (
        runtime_defaults_by_name.get(workflow.runtime_profile, "")
        if workflow.runtime_profile
        else ""
    )
    canvas_metadata = canvas_metadata_by_name.get(effective_output_surface, {})
    missing_output_surfaces = (
        [effective_output_surface]
        if effective_output_surface and effective_output_surface not in available_output_surfaces
        else []
    )
    execution_boundaries = _wf.workflow_manager._infer_execution_boundaries(workflow)
    risk_level = _wf.workflow_manager._infer_risk_level(workflow)
    policy_modes = _wf.workflow_manager._infer_policy_modes(workflow)
    requires_approval = (
        risk_level == "high"
        or ("external_mcp" in execution_boundaries and mcp_mode == "approval")
    )
    return {
        "valid": True,
        "errors": [],
        "workflow": {
            "name": workflow.name,
            "tool_name": workflow.tool_name,
            "description": workflow.description,
            "inputs": workflow.inputs,
            "requires_tools": workflow.requires_tools,
            "requires_skills": workflow.requires_skills,
            "runtime_profile": workflow.runtime_profile,
            "output_surface": effective_output_surface,
            "declared_output_surface": declared_output_surface,
            "effective_output_surface": effective_output_surface,
            "output_surface_title": str(canvas_metadata.get("title") or ""),
            "output_surface_sections": list(canvas_metadata.get("sections") or []),
            "output_surface_artifact_types": list(canvas_metadata.get("artifact_types") or []),
            "user_invocable": workflow.user_invocable,
            "enabled": workflow.enabled,
            "file_path": workflow.file_path,
            "step_count": len(workflow.steps),
            "policy_modes": policy_modes,
            "execution_boundaries": execution_boundaries,
            "risk_level": risk_level,
            "accepts_secret_refs": _wf.workflow_manager._accepts_secret_refs(workflow),
        },
        "runtime_ready": (
            not missing_tools
            and not missing_skills
            and not missing_runtime_profiles
            and not missing_output_surfaces
            and workflow.enabled
        ),
        "missing_tools": missing_tools,
        "missing_skills": missing_skills,
        "missing_runtime_profiles": missing_runtime_profiles,
        "missing_output_surfaces": missing_output_surfaces,
        "requires_approval": requires_approval,
    }



def _as_record(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}



def _normalize_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    normalized: dict[str, None] = {}
    for item in value:
        text = str(item).strip()
        if text:
            normalized[text] = None
    return sorted(normalized)



def _normalize_source_systems(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, bool, tuple[str, ...]]] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        server_name = str(item.get("server_name") or "").strip()
        hostname = str(item.get("hostname") or "").strip()
        source = str(item.get("source") or "").strip()
        authenticated_source = bool(item.get("authenticated_source", False))
        credential_sources = tuple(_normalize_string_list(item.get("credential_sources")))
        key = (
            server_name,
            hostname,
            source,
            authenticated_source,
            credential_sources,
        )
        if key in seen:
            continue
        seen.add(key)
        normalized.append(
            {
                "server_name": server_name,
                "hostname": hostname,
                "source": source,
                "authenticated_source": authenticated_source,
                "credential_sources": list(credential_sources),
            }
        )
    normalized.sort(
        key=lambda item: (
            str(item.get("server_name") or ""),
            str(item.get("hostname") or ""),
            str(item.get("source") or ""),
            bool(item.get("authenticated_source", False)),
            tuple(item.get("credential_sources") or []),
        )
    )
    return normalized



def _normalize_credential_egress_policies(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str, tuple[str, ...]]] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        mode = str(item.get("mode") or "").strip()
        transport = str(item.get("transport") or "").strip()
        allowed_hosts = tuple(_normalize_string_list(item.get("allowed_hosts")))
        key = (mode, transport, allowed_hosts)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(
            {
                "mode": mode or "unknown",
                "transport": transport or "unknown",
                "allowed_hosts": list(allowed_hosts),
            }
        )
    normalized.sort(
        key=lambda item: (
            str(item.get("mode") or ""),
            str(item.get("transport") or ""),
            tuple(item.get("allowed_hosts") or []),
        )
    )
    return normalized



def _normalize_trust_partition(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    mode = str(value.get("mode") or "").strip()
    if not mode:
        return None
    return {
        "mode": mode,
        "background_capable": bool(value.get("background_capable", False)),
        "authenticated_source": bool(value.get("authenticated_source", False)),
        "credential_egress_policy_count": int(value.get("credential_egress_policy_count", 0) or 0),
        "blocked": bool(value.get("blocked", False)),
    }



def _normalize_approval_context(value: Any, *, workflow_name: str | None = None) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    risk_level = str(value.get("risk_level") or "").strip()
    execution_boundaries = _normalize_string_list(value.get("execution_boundaries"))
    step_tools = _normalize_string_list(value.get("step_tools"))
    delegated_specialists = _normalize_string_list(value.get("delegated_specialists"))
    delegated_tool_names = _normalize_string_list(value.get("delegated_tool_names"))
    authenticated_source = bool(value.get("authenticated_source", False))
    delegation_target_unresolved = bool(value.get("delegation_target_unresolved", False))
    source_systems = _normalize_source_systems(value.get("source_systems"))
    credential_egress_policies = _normalize_credential_egress_policies(value.get("credential_egress_policies"))
    trust_partition = _normalize_trust_partition(value.get("trust_partition"))
    if not any(
        [
            risk_level,
            execution_boundaries,
            step_tools,
            delegated_specialists,
            delegated_tool_names,
            "accepts_secret_refs" in value,
            authenticated_source,
            delegation_target_unresolved,
            source_systems,
            credential_egress_policies,
            trust_partition,
        ]
    ):
        return None
    normalized: dict[str, Any] = {
        "workflow_name": str(value.get("workflow_name") or workflow_name or "").strip() or None,
        "risk_level": risk_level or "unknown",
        "execution_boundaries": execution_boundaries,
        "accepts_secret_refs": bool(value.get("accepts_secret_refs", False)),
        "step_tools": step_tools,
    }
    if delegated_specialists:
        normalized["delegated_specialists"] = delegated_specialists
    if delegated_tool_names:
        normalized["delegated_tool_names"] = delegated_tool_names
    if authenticated_source:
        normalized["authenticated_source"] = True
    if delegation_target_unresolved:
        normalized["delegation_target_unresolved"] = True
    if source_systems:
        normalized["source_systems"] = source_systems
    if credential_egress_policies:
        normalized["credential_egress_policies"] = credential_egress_policies
    if trust_partition:
        normalized["trust_partition"] = trust_partition
    return normalized



def _workflow_current_approval_context(
    *,
    workflow_name: str,
    workflow_meta: dict[str, Any],
) -> dict[str, Any]:
    normalized = _normalize_approval_context(
        workflow_meta.get("approval_context"),
        workflow_name=workflow_name,
    )
    if normalized is not None:
        return normalized
    normalized = {
        "workflow_name": workflow_name,
        "risk_level": str(workflow_meta.get("risk_level") or "high"),
        "execution_boundaries": _normalize_string_list(
            workflow_meta.get("execution_boundaries") or ["unknown"]
        ),
        "accepts_secret_refs": bool(workflow_meta.get("accepts_secret_refs", False)),
        "step_tools": _normalize_string_list(workflow_meta.get("step_tools")),
    }
    if bool(workflow_meta.get("authenticated_source", False)):
        normalized["authenticated_source"] = True
    source_systems = _normalize_source_systems(workflow_meta.get("source_systems"))
    if source_systems:
        normalized["source_systems"] = source_systems
    credential_egress_policies = _normalize_credential_egress_policies(workflow_meta.get("credential_egress_policies"))
    if credential_egress_policies:
        normalized["credential_egress_policies"] = credential_egress_policies
    trust_partition = _normalize_trust_partition(workflow_meta.get("trust_partition"))
    if trust_partition:
        normalized["trust_partition"] = trust_partition
    return normalized



def _approval_context_surface_summary(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    summary = {
        "workflow_name": str(value.get("workflow_name") or ""),
        "risk_level": str(value.get("risk_level") or "unknown"),
        "execution_boundaries": _normalize_string_list(value.get("execution_boundaries")),
        "accepts_secret_refs": bool(value.get("accepts_secret_refs", False)),
        "step_tools": _normalize_string_list(value.get("step_tools")),
        "authenticated_source": bool(value.get("authenticated_source", False)),
        "source_systems": _normalize_source_systems(value.get("source_systems")),
        "credential_egress_policies": _normalize_credential_egress_policies(value.get("credential_egress_policies")),
        "delegated_specialists": _normalize_string_list(value.get("delegated_specialists")),
        "delegated_tool_names": _normalize_string_list(value.get("delegated_tool_names")),
        "delegation_target_unresolved": bool(value.get("delegation_target_unresolved", False)),
        "trust_partition": _normalize_trust_partition(value.get("trust_partition")),
    }
    return summary



def _approval_context_changed_fields(
    *,
    recorded: dict[str, Any] | None,
    current: dict[str, Any] | None,
) -> list[str]:
    if not isinstance(recorded, dict) or not isinstance(current, dict):
        return []
    changed_fields: list[str] = []
    for field_name in (
        "risk_level",
        "execution_boundaries",
        "accepts_secret_refs",
        "step_tools",
        "authenticated_source",
        "source_systems",
        "credential_egress_policies",
        "delegated_specialists",
        "delegated_tool_names",
        "delegation_target_unresolved",
        "trust_partition",
    ):
        if recorded.get(field_name) != current.get(field_name):
            changed_fields.append(field_name)
    return changed_fields



def _workflow_trust_boundary_payload(
    *,
    workflow_name: str,
    recorded_approval_context: dict[str, Any] | None,
    current_approval_context: dict[str, Any] | None,
    approval_context_mismatch: bool,
    approval_context_missing_for_protected_surface: bool,
) -> dict[str, Any]:
    if approval_context_mismatch:
        return {
            "status": "changed",
            "blocked": True,
            "reason": "approval_context_changed",
            "message": (
                f"Workflow '{workflow_name}' changed its trust boundary after this run. "
                "Start a fresh run instead of replaying or resuming."
            ),
            "requires_fresh_run": True,
            "changed_fields": _approval_context_changed_fields(
                recorded=recorded_approval_context,
                current=current_approval_context,
            ),
            "recorded": _approval_context_surface_summary(recorded_approval_context),
            "current": _approval_context_surface_summary(current_approval_context),
        }
    if approval_context_missing_for_protected_surface:
        return {
            "status": "missing",
            "blocked": True,
            "reason": "approval_context_missing",
            "message": (
                f"Workflow '{workflow_name}' predates trust-boundary tracking for its current privileged surface. "
                "Start a fresh run instead of replaying or resuming."
            ),
            "requires_fresh_run": True,
            "changed_fields": [],
            "recorded": None,
            "current": _approval_context_surface_summary(current_approval_context),
        }
    return {
        "status": "stable",
        "blocked": False,
        "reason": None,
        "message": None,
        "requires_fresh_run": False,
        "changed_fields": [],
        "recorded": _approval_context_surface_summary(recorded_approval_context),
        "current": _approval_context_surface_summary(current_approval_context),
    }



def _workflow_recovery_message(
    *,
    workflow_name: str,
    trust_boundary: dict[str, Any],
    pending_approval_count: int,
    availability: str,
) -> str | None:
    if bool(trust_boundary.get("blocked")):
        message = trust_boundary.get("message")
        return str(message) if isinstance(message, str) and message.strip() else None
    if pending_approval_count > 0:
        return f"Review pending approval(s) for workflow '{workflow_name}' before replaying."
    if availability != "ready":
        return f"Repair workflow '{workflow_name}' before replaying."
    return None



def _workflow_runtime_approval_contexts() -> dict[str, dict[str, Any]]:
    from src.api import workflows as _wf
    base_tools, active_skill_names, _mcp_mode = _wf.get_base_tools_and_active_skills()
    runtime_contexts: dict[str, dict[str, Any]] = {}
    for tool in _wf.workflow_manager.build_workflow_tools(base_tools, active_skill_names):
        tool_name = getattr(tool, "name", None)
        if not isinstance(tool_name, str) or not tool_name.startswith("workflow_"):
            continue
        hook = getattr(tool, "get_approval_context", None)
        if not callable(hook):
            continue
        normalized = _normalize_approval_context(
            hook({}),
            workflow_name=_workflow_name_from_tool(tool_name),
        )
        if normalized is not None:
            runtime_contexts[tool_name] = normalized
    return runtime_contexts



def _workflow_name_from_tool(tool_name: str) -> str:
    if tool_name.startswith("workflow_"):
        return tool_name.removeprefix("workflow_").replace("_", "-")
    return tool_name



def _extract_artifact_paths(value: Any) -> list[str]:
    paths: list[str] = []

    def visit(current: Any, key_hint: str | None = None) -> None:
        if isinstance(current, list):
            for item in current:
                visit(item, key_hint)
            return
        if isinstance(current, dict):
            for key, inner in current.items():
                visit(inner, key)
            return
        if (
            key_hint == "file_path"
            and isinstance(current, str)
            and current.strip()
            and current not in paths
        ):
            paths.append(current)

    visit(value)
    return paths



def _workflow_run_identity_value(run: dict[str, Any], *names: str) -> Any:
    """Read a workflow identity field from its canonical projection sources."""
    metadata = run.get("metadata")
    metadata = _raw if isinstance(_raw := metadata, dict) else {}
    durable = metadata.get("durable_job")
    durable = _raw if isinstance(_raw := durable, dict) else {}
    declared_authority = run.get("declared_authority")
    declared_authority = _raw if isinstance(_raw := declared_authority, dict) else {}
    approval_context = run.get("approval_context")
    approval_context = _raw if isinstance(_raw := approval_context, dict) else {}
    for source in (run, metadata, durable, declared_authority, approval_context):
        for name in names:
            if source.get(name) is not None:
                return source.get(name)
    return None

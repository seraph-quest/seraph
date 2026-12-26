"""Workflow approval matching, branch lineage, resume planning, replay policy, and run listing."""

from collections import defaultdict
from datetime import (
    datetime,
    timezone,
)
import json
from typing import Any
from fastapi import HTTPException
from sqlmodel import (
    col,
    select,
)
from src.api.capabilities import _recommended_tool_policy_mode
from src.agent.session import session_manager
from src.artifacts.registry import artifact_records_from_paths
from src.approval.repository import fingerprint_tool_call
from src.audit.repository import audit_repository
from src.db.engine import get_session
from src.db.models import AuditEvent
from src.workflows.manager import (
    _workflow_canonical_lease_owner,
    approval_context_requires_tracked_lineage,
)
from src.workflows.durable_state import workflow_state_repository
from src.workflows.job_runtime import (
    DurableJobError,
    durable_lease_id,
)
from src.workflows.run_identity import (
    build_workflow_run_identity,
    parse_workflow_run_identity,
)

from src.api.workflows_projections import _safe_workflow_token
from src.api.workflows_identity import (
    _as_record,
    _canonical_workflow_projection_input,
    _extract_artifact_paths,
    _is_typed_workflow_run,
    _normalize_approval_context,
    _positive_json_integer,
    _safe_workflow_identity,
    _safe_workflow_receipt,
    _safe_workflow_run_projection,
    _workflow_authority_budget_microusd,
    _workflow_current_approval_context,
    _workflow_identity_binding_detail,
    _workflow_name_from_tool,
    _workflow_owner_is_bound,
    _workflow_recovery_identity_detail,
    _workflow_recovery_message,
    _workflow_replay_block_detail,
    _workflow_run_identity_value,
    _workflow_runtime_approval_contexts,
    _workflow_trust_boundary_payload,
)

def _workflow_event_fingerprint(tool_name: str, details: dict[str, Any]) -> str:
    run_fingerprint = details.get("run_fingerprint")
    if isinstance(run_fingerprint, str) and run_fingerprint.strip():
        return run_fingerprint
    arguments = _as_record(details.get("arguments"))
    if arguments:
        return fingerprint_tool_call(
            tool_name,
            arguments,
            approval_context=_normalize_approval_context(details.get("approval_context")),
        )
    return "none"



def _workflow_projection_key(event: dict[str, Any], details: dict[str, Any]) -> str:
    durable_run_identity = details.get("durable_run_identity")
    if isinstance(durable_run_identity, str) and durable_run_identity.strip():
        return durable_run_identity.strip()
    tool_name = str(event.get("tool_name") or "workflow")
    fingerprint = _workflow_event_fingerprint(tool_name, details)
    return build_workflow_run_identity(
        event.get("session_id") if isinstance(event.get("session_id"), str) else None,
        tool_name,
        fingerprint,
        run_discriminator=_workflow_run_discriminator(details),
    )



def _workflow_projection_prefix(session_id: str | None, tool_name: str) -> str:
    return f"{session_id or 'global'}:{tool_name}:"



def _workflow_run_discriminator(details: dict[str, Any]) -> str | None:
    call_event_id = details.get("call_event_id")
    if isinstance(call_event_id, str) and call_event_id.strip():
        return call_event_id.strip()
    return None



def _workflow_identity_discriminator(event: dict[str, Any], details: dict[str, Any]) -> str | None:
    run_discriminator = _workflow_run_discriminator(details)
    if run_discriminator is not None:
        return run_discriminator
    if str(event.get("event_type") or "") == "tool_call":
        event_id = event.get("id")
        if isinstance(event_id, str) and event_id.strip():
            return event_id.strip()
    return None



def _approval_projection_key(
    *,
    session_id: str | None,
    tool_name: str,
    fingerprint: str | None,
) -> str:
    return f"{session_id or 'global'}:{tool_name}:{fingerprint or 'none'}"



def _workflow_run_approval_key(run: dict[str, Any]) -> str:
    tool_name = str(run.get("tool_name") or "workflow")
    run_fingerprint = run.get("run_fingerprint")
    fingerprint = (
        run_fingerprint
        if isinstance(run_fingerprint, str) and run_fingerprint.strip()
        else (
            fingerprint_tool_call(
                tool_name,
                run.get("arguments") or {},
                approval_context=_normalize_approval_context(run.get("approval_context")),
            )
            if run.get("arguments")
            else None
        )
    )
    return _approval_projection_key(
        session_id=run.get("session_id") if isinstance(run.get("session_id"), str) else None,
        tool_name=tool_name,
        fingerprint=fingerprint,
    )



def _workflow_approval_value(approval: dict[str, Any], *names: str) -> Any:
    """Read an approval identity field from its flattened or nested receipt."""
    details = approval.get("details")
    nested = _raw if isinstance(_raw := details, dict) else {}
    for name in names:
        if approval.get(name) is not None:
            return approval.get(name)
        if nested.get(name) is not None:
            return nested.get(name)
    return None



def _workflow_approval_expiry(approval: dict[str, Any]) -> datetime | None:
    """Parse the finite decision deadline carried by a pending projection."""
    value = _workflow_approval_value(
        approval,
        "approval_owner_expires_at",
        "approval_expires_at",
        "decision_expires_at",
        "expires_at",
    )
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)



def _workflow_approval_matches_identity(
    run: dict[str, Any],
    approval: dict[str, Any],
) -> bool:
    """Require a pending approval to carry the complete run authority identity."""
    if not isinstance(approval, dict):
        return False
    expected_run_identity = str(
        _workflow_run_identity_value(run, "run_identity", "workflow_run_identity", "job_id")
        or ""
    ).strip()
    approval_run_identity = str(
        _workflow_approval_value(
            approval,
            "workflow_run_identity",
            "run_identity",
            "durable_job_id",
            "job_id",
        )
        or ""
    ).strip()
    if not expected_run_identity or approval_run_identity != expected_run_identity:
        return False

    expected_workflow = str(
        _workflow_run_identity_value(run, "workflow_name", "tool_name") or ""
    ).strip()
    approval_workflow = str(
        _workflow_approval_value(approval, "workflow_name")
        or _workflow_approval_value(approval, "tool_name")
        or ""
    ).strip()
    if not expected_workflow or approval_workflow not in {
        expected_workflow,
        str(_workflow_run_identity_value(run, "tool_name") or "").strip(),
    }:
        return False

    expected_session = str(
        _workflow_run_identity_value(run, "session_id", "thread_id") or ""
    ).strip()
    approval_session = str(_workflow_approval_value(approval, "session_id") or "").strip()
    if not expected_session or approval_session != expected_session:
        return False

    expected_conversation = str(
        _workflow_run_identity_value(
            run,
            "conversation_id",
            "approval_conversation_id",
        )
        or expected_session
        or ""
    ).strip()
    approval_conversation = str(
        _workflow_approval_value(
            approval,
            "conversation_id",
            "approval_conversation_id",
        )
        or ""
    ).strip()
    if not expected_conversation or not approval_conversation or approval_conversation != expected_conversation:
        return False

    expected_operator_session = str(
        _workflow_run_identity_value(
            run,
            "operator_session_id",
            "approval_owner_operator_session_id",
            "approval_owner_auth_session_id",
        )
        or ""
    ).strip()
    approval_operator_session = str(
        _workflow_approval_value(
            approval,
            "operator_session_id",
            "approval_owner_operator_session_id",
            "approval_owner_auth_session_id",
        )
        or ""
    ).strip()
    if (
        not expected_operator_session
        or not approval_operator_session
        or approval_operator_session != expected_operator_session
    ):
        return False

    expected_owner_kind = str(_workflow_run_identity_value(run, "owner_kind") or "").strip()
    approval_owner_kind = str(
        _workflow_approval_value(approval, "owner_kind", "approval_owner_kind") or ""
    ).strip()
    if not expected_owner_kind or approval_owner_kind != expected_owner_kind:
        return False

    expected_owner = str(
        _workflow_run_identity_value(run, "owner_principal_id") or ""
    ).strip()
    approval_owner = str(
        _workflow_approval_value(
            approval,
            "owner_principal_id",
            "approval_owner_principal_id",
        )
        or ""
    ).strip()
    if not expected_owner or approval_owner != expected_owner:
        return False

    for field_name in ("goal_id", "criterion_id", "candidate_id"):
        expected = str(_workflow_run_identity_value(run, field_name) or "").strip()
        actual = str(_workflow_approval_value(approval, field_name) or "").strip()
        if actual != expected:
            return False
    for field_name in ("goal_revision", "plan_revision"):
        expected_int = _positive_json_integer(_workflow_run_identity_value(run, field_name))
        actual_int = _positive_json_integer(_workflow_approval_value(approval, field_name))
        if expected_int is None or actual_int is None or actual_int != expected_int:
            return False

    status = str(_workflow_approval_value(approval, "status") or "").strip().lower()
    if status not in {"pending", "awaiting_approval", "approval_required"}:
        return False
    expiry = _workflow_approval_expiry(approval)
    if expiry is None or expiry <= datetime.now(timezone.utc):
        return False

    pending_ids = run.get("pending_approval_ids")
    approval_id = str(_workflow_approval_value(approval, "id", "approval_id") or "").strip()
    if isinstance(pending_ids, list) and pending_ids:
        if not approval_id or approval_id not in {
            str(item).strip() for item in pending_ids if str(item).strip()
        }:
            return False
    return bool(approval_id)



def _workflow_unique_approval(
    run: dict[str, Any],
    approvals: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the sole authority-bound approval; ambiguity fails closed."""
    if not approvals:
        return None
    matches = [
        approval
        for approval in approvals
        if _workflow_approval_matches_identity(run, approval)
    ]
    if len(matches) != 1:
        raise HTTPException(status_code=409, detail="workflow_approval_ambiguous")
    return matches[0]



def _workflow_identity_fields(value: Any) -> dict[str, Any]:
    record = _as_record(value)
    if record is None:
        return {}
    metadata = _as_record(record.get("metadata"))
    durable = _as_record(metadata.get("durable_job")) if metadata else None
    arguments = _as_record(record.get("arguments"))
    authority = _as_record(record.get("declared_authority"))
    sources = (record, metadata, durable, authority, arguments)
    fields: dict[str, Any] = {}
    for name in (
        "owner_kind",
        "owner_principal_id",
        "service_id",
        "conversation_id",
        "approval_conversation_id",
        "operator_session_id",
        "approval_owner_operator_session_id",
        "approval_owner_auth_session_id",
    ):
        for source in sources[:-1]:
            candidate = source.get(name) if source else None
            if candidate is not None and str(candidate).strip():
                fields[name] = str(candidate).strip()
                break
    for name in ("goal_id", "criterion_id", "candidate_id"):
        for source in sources:
            candidate = source.get(name) if source else None
            if candidate is not None and str(candidate).strip():
                fields[name] = str(candidate).strip()
                break
    for name in ("goal_revision", "plan_revision"):
        for source in sources:
            candidate = source.get(name) if source else None
            if isinstance(candidate, bool):
                continue
            normalized = _positive_json_integer(candidate)
            if normalized is not None:
                fields[name] = normalized
                break
    return fields



def _workflow_replay_draft(
    workflow_name: str,
    arguments: dict[str, Any] | None,
    *,
    control_inputs: dict[str, Any] | None = None,
) -> str:
    serialized_items: list[str] = []
    for key, value in (arguments or {}).items():
        serialized_items.append(f"{key}={json.dumps(value, ensure_ascii=False)}")
    for key, value in (control_inputs or {}).items():
        if value is None:
            continue
        serialized_items.append(f"{key}={json.dumps(value, ensure_ascii=False)}")
    if not serialized_items:
        return f'Run workflow "{workflow_name}".'
    return f'Run workflow "{workflow_name}" with {", ".join(serialized_items)}.'



def _workflow_retry_from_step_draft(
    workflow_name: str,
    *,
    step_id: str,
    arguments: dict[str, Any] | None,
    parent_run_identity: str | None = None,
    root_run_identity: str | None = None,
    branch_kind: str = "retry_failed_step",
    branch_depth: int | None = None,
    parent_revision: int | None = None,
    parent_lease_id: str | None = None,
    parent_fencing_token: int | None = None,
) -> str:
    control_inputs: dict[str, Any] = {
        "_seraph_resume_from_step": step_id,
        "_seraph_branch_kind": branch_kind,
    }
    if parent_run_identity:
        control_inputs["_seraph_parent_run_identity"] = parent_run_identity
    if root_run_identity:
        control_inputs["_seraph_root_run_identity"] = root_run_identity
    if isinstance(branch_depth, int):
        control_inputs["_seraph_branch_depth"] = branch_depth
    if isinstance(parent_revision, int):
        control_inputs["_seraph_parent_revision"] = parent_revision
    if isinstance(parent_lease_id, str) and parent_lease_id.strip():
        control_inputs["_seraph_parent_lease_id"] = parent_lease_id.strip()
    if isinstance(parent_fencing_token, int) and parent_fencing_token > 0:
        control_inputs["_seraph_parent_fencing_token"] = parent_fencing_token
    return _workflow_replay_draft(
        workflow_name,
        arguments,
        control_inputs=control_inputs,
    )



def _workflow_parent_recovery_metadata(
    run: dict[str, Any],
) -> tuple[int | None, str | None, int | None]:
    """Read only the lease metadata needed to bind a manual recovery draft."""
    metadata = _raw if isinstance(_raw := run.get("metadata"), dict) else {}
    orchestration = run.get("orchestration_v2")
    if not isinstance(orchestration, dict):
        orchestration = metadata.get("orchestration_v2")
    if not isinstance(orchestration, dict) and _is_typed_workflow_run(run):
        orchestration = {
            "revision": run.get("revision"),
            "lease": run.get("lease"),
        }
    if not isinstance(orchestration, dict):
        return None, None, None
    lease = orchestration.get("lease")
    lease_id = lease.get("lease_id") if isinstance(lease, dict) else None
    try:
        revision = int(orchestration["revision"]) if orchestration.get("revision") is not None else None
    except (TypeError, ValueError):
        revision = None
    try:
        raw_fence = lease.get("fencing_token") if isinstance(lease, dict) else None
        fencing_token = int(raw_fence) if raw_fence is not None else None
    except (TypeError, ValueError):
        fencing_token = None
    if _is_typed_workflow_run(run):
        # Schema-v2 has no mutable lease-id column.  Always derive the
        # recovery handle from the canonical identity and fence so an old or
        # caller-supplied lease label cannot become recovery authority.
        try:
            typed_run_identity = str(run.get("run_identity") or run.get("job_id") or "").strip()
            if typed_run_identity and fencing_token is not None:
                lease_id = durable_lease_id(typed_run_identity, fencing_token)
        except (TypeError, ValueError, OverflowError):
            lease_id = None
        if revision is None:
            try:
                raw_lease_rev = lease.get("revision") if isinstance(lease, dict) else None
                revision = int(raw_lease_rev) if raw_lease_rev is not None else None
            except (TypeError, ValueError, OverflowError):
                revision = None
    return revision, str(lease_id).strip() if lease_id else None, fencing_token



def _workflow_branch_lineage(
    *,
    run_identity: str,
    details: dict[str, Any],
    approvals: list[dict[str, Any]],
    continued_error_steps: list[str],
) -> dict[str, Any]:
    parent_run_identity = details.get("parent_run_identity")
    if not isinstance(parent_run_identity, str) or not parent_run_identity.strip():
        parent_run_identity = None
    root_run_identity = details.get("root_run_identity")
    if not isinstance(root_run_identity, str) or not root_run_identity.strip():
        root_run_identity = parent_run_identity or run_identity
    branch_kind = details.get("branch_kind")
    if not isinstance(branch_kind, str) or not branch_kind.strip():
        if approvals:
            branch_kind = "approval_resume"
        elif continued_error_steps:
            branch_kind = "retry_failed_step"
        else:
            branch_kind = "replay_from_start"
    branch_depth = details.get("branch_depth")
    if not isinstance(branch_depth, int) or branch_depth < 0:
        branch_depth = 1 if parent_run_identity else 0
    return {
        "parent_run_identity": parent_run_identity,
        "root_run_identity": root_run_identity,
        "branch_kind": branch_kind,
        "branch_depth": branch_depth,
        "is_branch_run": parent_run_identity is not None,
    }



def _workflow_checkpoint_candidates(
    run: dict[str, Any],
    *,
    approvals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    workflow_name = str(run["workflow_name"])
    approval = _workflow_unique_approval(run, approvals)
    arguments = run.get("arguments")
    continued_error_steps = set(str(step_id) for step_id in run.get("continued_error_steps", []))
    root_run_identity = (
        str(run.get("root_run_identity"))
        if isinstance(run.get("root_run_identity"), str) and str(run.get("root_run_identity")).strip()
        else str(run.get("run_identity") or "")
    )
    raw_branch_depth = run.get("branch_depth")
    next_branch_depth = (
        raw_branch_depth + 1
        if isinstance(raw_branch_depth, int) and raw_branch_depth >= 0
        else (1 if run.get("run_identity") else 0)
    )
    parent_revision, parent_lease_id, parent_fencing_token = _workflow_parent_recovery_metadata(run)
    candidates: list[dict[str, Any]] = []
    if approval is not None:
        candidates.append({
            "step_id": "approval_gate",
            "label": "Approval gate",
            "kind": "approval_gate",
            "status": "pending",
            "step_tool": None,
            "resume_draft": None,
            "continue_message": (
                approval.get("resume_message")
                if isinstance(approval, dict)
                else None
            ),
        })
    for index, step in enumerate(run.get("step_records", []) or []):
        if not isinstance(step, dict):
            continue
        step_id = str(step.get("id") or "").strip()
        if not step_id:
            continue
        step_tool = str(step.get("tool") or "tool")
        step_status = str(step.get("status") or "unknown")
        is_failed = step_id in continued_error_steps or step_status in {"failed", "continued_error"}
        resume_supported = bool(run.get("checkpoint_context_available")) or index == 0
        candidates.append({
            "step_id": step_id,
            "label": f"{step_id} ({step_tool})",
            "kind": "retry_failed_step" if is_failed else "branch_from_checkpoint",
            "status": step_status,
            "step_tool": step_tool,
            "resume_draft": (
                _workflow_retry_from_step_draft(
                    workflow_name,
                    step_id=step_id,
                    arguments=arguments,
                    parent_run_identity=str(run.get("run_identity") or "") or None,
                    root_run_identity=root_run_identity or None,
                    branch_kind="retry_failed_step" if is_failed else "branch_from_checkpoint",
                    branch_depth=next_branch_depth,
                    parent_revision=parent_revision,
                    parent_lease_id=parent_lease_id,
                    parent_fencing_token=parent_fencing_token,
                )
                if resume_supported
                else None
            ),
            "continue_message": None,
            "resume_supported": resume_supported,
        })
    return candidates



def _resolve_resume_step_id(
    run: dict[str, Any],
    *,
    checkpoint_candidates: list[dict[str, Any]],
    requested_step_id: str | None = None,
) -> str | None:
    candidate_ids = {
        str(checkpoint.get("step_id") or "")
        for checkpoint in checkpoint_candidates
        if isinstance(checkpoint, dict)
    }
    has_pending_approval = "approval_gate" in candidate_ids
    if isinstance(requested_step_id, str) and requested_step_id.strip():
        normalized = requested_step_id.strip()
        if normalized not in candidate_ids:
            raise HTTPException(
                status_code=404,
                detail=f"Workflow run '{run['run_identity']}' has no checkpoint '{normalized}'",
            )
        if has_pending_approval and normalized != "approval_gate":
            raise HTTPException(
                status_code=409,
                detail="Workflow run must clear the approval gate before branching from a later checkpoint",
            )
        if normalized == "approval_gate":
            return normalized
        return normalized
    if run.get("resume_from_step"):
        normalized = str(run["resume_from_step"])
        if normalized in candidate_ids:
            selected_checkpoint = next(
                (
                    checkpoint for checkpoint in checkpoint_candidates
                    if str(checkpoint.get("step_id") or "") == normalized
                ),
                None,
            )
            if (
                normalized != "approval_gate"
                and isinstance(selected_checkpoint, dict)
                and selected_checkpoint.get("resume_supported") is False
            ):
                return None
            return normalized
    return None



def _workflow_resume_plan(
    run: dict[str, Any],
    *,
    approvals: list[dict[str, Any]],
    requested_step_id: str | None = None,
) -> dict[str, Any]:
    replay_block_reason = str(run.get("replay_block_reason") or "").strip() or None
    if replay_block_reason:
        raise HTTPException(status_code=409, detail=_workflow_replay_block_detail(replay_block_reason))
    if run.get("replay_allowed") is False:
        raise HTTPException(status_code=409, detail="workflow_replay_blocked")
    checkpoint_candidates = _workflow_checkpoint_candidates(run, approvals=approvals)
    resume_step_id = _resolve_resume_step_id(
        run,
        checkpoint_candidates=checkpoint_candidates,
        requested_step_id=requested_step_id,
    )
    selected_checkpoint = next(
        (
            checkpoint for checkpoint in checkpoint_candidates
            if str(checkpoint.get("step_id") or "") == str(resume_step_id or "")
        ),
        None,
    )
    if (
        isinstance(selected_checkpoint, dict)
        and resume_step_id is not None
        and resume_step_id != "approval_gate"
        and selected_checkpoint.get("resume_supported") is False
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Workflow run '{run['run_identity']}' cannot branch from checkpoint "
                f"'{resume_step_id}' because the parent run did not persist reusable checkpoint state"
            ),
        )
    branch_kind = str(run.get("branch_kind") or "replay_from_start")
    if resume_step_id == "approval_gate":
        branch_kind = "approval_resume"
    elif isinstance(selected_checkpoint, dict):
        checkpoint_kind = str(selected_checkpoint.get("kind") or "")
        if checkpoint_kind == "retry_failed_step":
            branch_kind = "retry_failed_step"
        elif checkpoint_kind == "branch_from_checkpoint":
            branch_kind = "branch_from_checkpoint"
    replay_draft = (
        str(selected_checkpoint.get("resume_draft"))
        if isinstance(selected_checkpoint, dict) and selected_checkpoint.get("resume_draft")
        else run.get("retry_from_step_draft")
    )
    if not replay_draft and run.get("replay_draft"):
        replay_draft = str(run["replay_draft"])
    parent_revision, parent_lease_id, parent_fencing_token = _workflow_parent_recovery_metadata(run)
    return {
        "source_run_identity": run["run_identity"],
        "parent_run_identity": run["run_identity"],
        "root_run_identity": run.get("root_run_identity") or run["run_identity"],
        "thread_id": run.get("thread_id") or run.get("session_id"),
        "branch_kind": branch_kind,
        "resume_from_step": resume_step_id,
        "resume_checkpoint_label": (
            selected_checkpoint.get("label")
            if isinstance(selected_checkpoint, dict)
            else run.get("resume_checkpoint_label")
        ),
        "replay_allowed": bool(run.get("replay_allowed")),
        "replay_block_reason": run.get("replay_block_reason"),
        "draft": replay_draft,
        "continue_message": (
            selected_checkpoint.get("continue_message")
            if isinstance(selected_checkpoint, dict)
            else None
        ) or run.get("thread_continue_message") or run.get("approval_recovery_message"),
        "requires_manual_execution": True,
        "checkpoint_candidates": checkpoint_candidates,
        "parent_revision": parent_revision,
        "parent_lease_id": parent_lease_id,
        "parent_fencing_token": parent_fencing_token,
        "replay_inputs": run.get("arguments") or {},
    }



async def _find_workflow_run_for_control(run_identity: str) -> dict[str, Any] | None:
    # Scope the projection and pending-approval lookup to the run's
    # server-generated conversation session before inspecting any durable state.
    from src.api import workflows as _wf
    session_id, _tool_name, _run_fingerprint, _run_discriminator = _parse_run_identity(run_identity)
    runs = await _wf._list_workflow_runs(limit=100, session_id=session_id)
    run = next((item for item in runs if item.get("run_identity") == run_identity), None)
    if run is not None:
        return run
    scoped_events, scoped_session_id = await _wf._load_workflow_events_for_identity(run_identity)
    if scoped_events:
        runs = await _wf._list_workflow_runs(
            limit=max(len(scoped_events), 1),
            session_id=scoped_session_id,
            events=scoped_events,
        )
        run = next((item for item in runs if item.get("run_identity") == run_identity), None)
    return run



async def _load_typed_workflow_run_for_control(
    run_identity: str,
    *,
    principal_id: str,
    session_id: str,
) -> dict[str, Any] | None:
    """Read the current canonical row before exposing or mutating recovery."""
    from src.api import workflows as _wf
    durable_run = await _wf.durable_job_repository.get_job(run_identity)
    if durable_run is None:
        return None
    if durable_run.get("job_kind") == "forgejo_issue_title_v1":
        raise HTTPException(status_code=409, detail="forgejo_fixed_private_controls_required")
    if durable_run.get("job_kind") == "github_followthrough_v1":
        # #1335: a GitHub publication is resumed, cancelled and reconciled only through
        # its own owner (``/api/capabilities/github/jobs/*``), where the GitHub seam
        # admits the approval-consuming transition. A generic resume or retry would
        # queue it, and spend its approval, around that admission.
        raise HTTPException(status_code=409, detail="github_followthrough_controls_required")
    if durable_run.get("job_kind") == "mail_reply_send_v1":
        # #1386: an approved reply is sent, cancelled and observed only through its own
        # owner (``/api/capabilities/mail/reply-sends/*``), where the mail seam admits
        # the paused -> queued transition. A generic resume would queue it around that.
        raise HTTPException(status_code=409, detail="mail_reply_send_controls_required")
    if durable_run.get("job_kind") == "calendar_reschedule_v1":
        # #1386: likewise an approved reschedule write, through
        # ``/api/capabilities/calendar/reschedule/operations/*`` and the calendar seam.
        raise HTTPException(status_code=409, detail="calendar_reschedule_controls_required")
    if durable_run.get("job_kind") == "connector_send_v1":
        # #1309 slice 4: a connector draft is sent, discarded and read back only through the
        # connector SDK (``connectors.sender``), whose queue check spends the exact approval.
        raise HTTPException(status_code=409, detail="connector_send_controls_required")
    run = _canonical_workflow_projection_input(durable_run)
    if not isinstance(run, dict):
        return None
    if not _workflow_owner_is_bound(run, principal_id):
        raise HTTPException(status_code=403, detail="workflow_owner_mismatch")
    identity_detail = _workflow_recovery_identity_detail(
        run=run,
        run_identity=run_identity,
        operator_session_id=session_id,
    )
    if identity_detail is not None:
        raise HTTPException(status_code=403, detail=identity_detail)
    return run



def _typed_workflow_control_detail(exc: Exception) -> str:
    message = str(exc).lower()
    if "approval" in message:
        return "workflow_approval_gate_blocked"
    if "lease" in message or "fenc" in message or "revision" in message:
        return "workflow_control_lease_blocked"
    if "retry" in message or "reconcil" in message or "effect" in message:
        return "workflow_recovery_blocked"
    if "terminal" in message or "transition" in message:
        return "workflow_transition_blocked"
    return "workflow_control_failed"



async def _control_typed_workflow_run(
    *,
    run_identity: str,
    action: str,
    run: dict[str, Any],
    principal_id: str,
    session_id: str,
    operator_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply operator controls through the canonical typed repository.

    Legacy V2 orchestration receipts and leases cannot safely interpret a
    schema-v2 job row.  This adapter keeps the existing API response shape
    while every state-changing action uses the job repository's CAS/fence
    methods.
    """
    from src.api import workflows as _wf
    current = await _wf._load_typed_workflow_run_for_control(
        run_identity,
        principal_id=principal_id,
        session_id=session_id,
    )
    if current is None:
        raise HTTPException(status_code=404, detail="workflow_run_not_found")
    run = current
    identity_detail = _wf._workflow_identity_binding_detail(
        run=run,
        run_identity=run_identity,
        operator_context=operator_context,
        require_plan_revision=True,
    )
    if identity_detail is not None:
        raise HTTPException(status_code=409, detail=identity_detail)
    goal_detail = await _wf._workflow_current_goal_binding_detail(run)
    if goal_detail is not None:
        raise HTTPException(status_code=409, detail=goal_detail)
    if run.get("job_kind") == "document_invoice_compare_v1" and action != "audit":
        raise HTTPException(status_code=409, detail="document_original_attempt_required")
    if run.get("job_kind") in {"local_json_format", "local_authored_json"} and action != "audit":
        raise HTTPException(status_code=409, detail="tool_package_original_attempt_required")
    lease = _raw if isinstance(_raw := run.get("lease"), dict) else {}
    lease_owner = str(lease.get("owner") or "").strip() or None
    try:
        raw_fence = lease.get("fencing_token")
        fencing_token = int(raw_fence) if raw_fence is not None else None
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=409, detail="workflow_control_lease_blocked") from exc
    try:
        raw_rev = run.get("revision")
        if raw_rev is None:
            raise TypeError("revision missing")
        revision = int(raw_rev)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=409, detail="workflow_control_lease_blocked") from exc
    if lease_owner and lease_owner != _workflow_canonical_lease_owner(run_identity):
        raise HTTPException(status_code=409, detail="workflow_control_lease_blocked")

    transition: dict[str, Any] | None = None
    receipt: dict[str, Any] | None = None
    if action == "audit":
        receipt = {
            "kind": "operator_control",
            "status": "recorded",
            "action": action,
            "revision": revision,
            "operator_visible": True,
        }
    else:
        try:
            if action == "pause":
                if lease_owner is None or fencing_token is None:
                    raise DurableJobError("active owner lease and fencing token are required")
                transition = await _wf.durable_job_repository.pause_job(
                    run_identity,
                    owner=lease_owner,
                    fencing_token=fencing_token,
                    expected_revision=revision,
                )
            elif action == "resume":
                if str(run.get("status") or "") == "awaiting_approval":
                    context = _raw if isinstance(_raw := operator_context, dict) else {}
                    supplied_receipt = context.get("approval_receipt")
                    if not isinstance(supplied_receipt, dict):
                        raise DurableJobError(
                            "approval resume requires a typed approval receipt"
                        )
                    approval_id = str(
                        context.get("approval_id")
                        or supplied_receipt.get("approval_id")
                        or ""
                    ).strip()
                    expires_at = supplied_receipt.get("expires_at")
                    if not approval_id or expires_at is None:
                        raise DurableJobError(
                            "approval resume requires a current authenticated approval"
                        )
                    transition = await _wf.durable_job_repository.resume_approved_job(
                        run_identity,
                        approval_receipt=supplied_receipt,
                        approval_id=approval_id,
                        authority_digest=str(run.get("authority_digest") or ""),
                        goal_id=run.get("goal_id"),
                        goal_revision=run.get("goal_revision"),
                        plan_revision=run.get("plan_revision"),
                        capability_version=str(run.get("capability_version") or ""),
                        owner_kind=str(run.get("owner_kind") or ""),
                        owner_principal_id=str(run.get("owner_principal_id") or ""),
                        service_id=run.get("service_id"),
                        budget_microusd=_workflow_authority_budget_microusd(run),
                        budget_digest=str(run.get("budget_digest") or ""),
                        operator_principal_id=principal_id,
                        operator_session_id=session_id,
                        expires_at=expires_at,
                        expected_revision=revision,
                    )
                else:
                    transition = await _wf.durable_job_repository.resume_job(
                        run_identity,
                        expected_revision=revision,
                    )
            elif action == "revoke":
                transition = await _wf.durable_job_repository.revoke_job(
                    run_identity,
                    owner=lease_owner,
                    fencing_token=fencing_token,
                    expected_revision=revision,
                )
            elif action == "retry":
                context = _raw if isinstance(_raw := operator_context, dict) else {}
                reconciliation_receipt = context.get("reconciliation_receipt")
                if not isinstance(reconciliation_receipt, dict):
                    raise DurableJobError("retry requires external-effect reconciliation")
                transition = await _wf.durable_job_repository.retry_job(
                    run_identity,
                    owner_kind=str(run.get("owner_kind") or "user"),
                    owner_principal_id=str(run.get("owner_principal_id") or principal_id),
                    service_id=run.get("service_id"),
                    reconciliation_receipt=reconciliation_receipt,
                    expected_revision=revision,
                )
            else:
                raise DurableJobError("typed workflow action requires a canonical transition")
        except HTTPException:
            raise
        except Exception as exc:
            detail = _typed_workflow_control_detail(exc)
            status_code = 423 if detail == "workflow_control_lease_blocked" else 409
            raise HTTPException(status_code=status_code, detail=detail) from exc
        receipt = transition.get("receipt") if isinstance(transition, dict) else None
        if not isinstance(receipt, dict):
            raise HTTPException(status_code=409, detail="workflow_transition_unavailable")
    refreshed_candidate = transition or run
    refreshed = _canonical_workflow_projection_input(refreshed_candidate) or refreshed_candidate
    return {
        "run_identity": _safe_workflow_identity(run_identity),
        "workflow_name": _safe_workflow_token(run.get("workflow_name"), fallback="workflow"),
        "action": action,
        "status": "recorded",
        "external_action_allowed": False,
        "control_receipt": _safe_workflow_receipt(receipt),
        "lease_receipt": None,
        "recovery_receipt": None,
        "transition_receipt": _safe_workflow_receipt(receipt),
        "resume_plan": None,
        "run": _safe_workflow_run_projection(refreshed),
    }



def _parse_run_identity(run_identity: str) -> tuple[str | None, str, str, str | None]:
    try:
        return parse_workflow_run_identity(run_identity)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=f"Workflow run '{run_identity}' not found") from exc



def _serialize_audit_event(event: AuditEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "session_id": event.session_id,
        "actor": event.actor,
        "event_type": event.event_type,
        "tool_name": event.tool_name,
        "risk_level": event.risk_level,
        "policy_mode": event.policy_mode,
        "summary": event.summary,
        "details": json.loads(event.details_json) if event.details_json else None,
        "created_at": event.created_at.isoformat(),
    }



async def _load_workflow_events_for_identity(run_identity: str) -> tuple[list[dict[str, Any]], str | None]:
    session_id, tool_name, _run_fingerprint, run_discriminator = _parse_run_identity(run_identity)
    async with get_session() as db:
        stmt = (
            select(AuditEvent)
            .where(AuditEvent.tool_name == tool_name)
            .order_by(col(AuditEvent.created_at).desc())
        )
        if session_id is None:
            stmt = stmt.where(col(AuditEvent.session_id).is_(None))
        else:
            stmt = stmt.where(AuditEvent.session_id == session_id)
        result = await db.execute(stmt)
        events = result.scalars().all()
    serialized = [_serialize_audit_event(event) for event in events]
    if run_discriminator is None:
        return serialized, session_id
    return [
        event
        for event in serialized
        if _workflow_identity_discriminator(event, _as_record(event.get("details"))) == run_discriminator
    ], session_id



def _workflow_replay_policy(
    *,
    availability: str,
    risk_level: str,
    execution_boundaries: list[str],
    accepts_secret_refs: bool,
    pending_approval_count: int,
    approval_context_mismatch: bool,
    approval_context_missing_for_protected_surface: bool,
) -> tuple[bool, str | None]:
    if approval_context_mismatch:
        return False, "approval_context_changed"
    if approval_context_missing_for_protected_surface:
        return False, "approval_context_missing"
    if availability == "disabled":
        return False, "workflow_disabled"
    if availability != "ready":
        return False, "workflow_unavailable"
    if pending_approval_count > 0:
        return False, "pending_approval"
    if accepts_secret_refs:
        return False, "secret_ref_surface"
    if any(
        boundary in {"secret_management", "secret_read", "secret_injection"}
        for boundary in execution_boundaries
    ):
        return False, "secret_bearing_boundary"
    if risk_level == "high":
        return False, "high_risk_requires_manual_reentry"
    return True, None



def _workflow_resume_surface_allowed(*, replay_block_reason: str | None) -> bool:
    return not bool(replay_block_reason)



def _workflow_repair_surface_allowed(*, replay_block_reason: str | None) -> bool:
    return not bool(replay_block_reason)



def _workflow_boundary_blocked(*, replay_block_reason: str | None) -> bool:
    return bool(replay_block_reason)



def _workflow_continue_message_allowed(
    *,
    replay_block_reason: str | None,
    approval_context: dict[str, Any] | None,
) -> bool:
    return not replay_block_reason



def workflow_surface_continue_message(run: dict[str, Any]) -> str | None:
    replay_block_reason = str(run.get("replay_block_reason") or "") or None
    if _workflow_boundary_blocked(replay_block_reason=replay_block_reason):
        if _workflow_continue_message_allowed(
            replay_block_reason=replay_block_reason,
            approval_context=_as_record(run.get("current_approval_context"))
            or _as_record(run.get("approval_context")),
        ):
            message = run.get("thread_continue_message")
            if isinstance(message, str) and message.strip():
                return message
        message = run.get("approval_recovery_message")
        return str(message) if isinstance(message, str) and message.strip() else None
    for value in (
        run.get("thread_continue_message"),
        run.get("approval_recovery_message"),
        run.get("retry_from_step_draft"),
        run.get("replay_draft"),
    ):
        if isinstance(value, str) and value.strip():
            return value
    return None



def workflow_surface_replay_draft(run: dict[str, Any]) -> str | None:
    replay_block_reason = str(run.get("replay_block_reason") or "") or None
    if _workflow_boundary_blocked(replay_block_reason=replay_block_reason):
        return None
    value = run.get("replay_draft")
    return str(value) if isinstance(value, str) and value.strip() else None



def workflow_surface_recommended_actions(run: dict[str, Any]) -> list[dict[str, Any]]:
    replay_block_reason = str(run.get("replay_block_reason") or "") or None
    if _workflow_boundary_blocked(replay_block_reason=replay_block_reason):
        return []
    value = run.get("replay_recommended_actions")
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]



def workflow_surface_resume_metadata(run: dict[str, Any]) -> dict[str, Any]:
    replay_block_reason = str(run.get("replay_block_reason") or "") or None
    blocked = _workflow_boundary_blocked(replay_block_reason=replay_block_reason)
    checkpoint_candidates = run.get("checkpoint_candidates")
    if not isinstance(checkpoint_candidates, list):
        checkpoint_candidates = []
    return {
        "replay_allowed": False if blocked else bool(run.get("replay_allowed")),
        "resume_from_step": None if blocked else run.get("resume_from_step"),
        "resume_checkpoint_label": None if blocked else run.get("resume_checkpoint_label"),
        "checkpoint_candidates": [] if blocked else checkpoint_candidates,
        "resume_plan": None if blocked else run.get("resume_plan"),
        "trust_boundary": run.get("trust_boundary"),
    }



def _workflow_runtime_statuses() -> dict[str, dict[str, Any]]:
    from src.api import workflows as _wf
    base_tools, active_skill_names, _ = _wf.get_base_tools_and_active_skills()
    available_tool_names = [tool.name for tool in base_tools]
    workflows = _wf.workflow_manager.list_workflows(
        available_tool_names=available_tool_names,
        active_skill_names=active_skill_names,
    )
    statuses: dict[str, dict[str, Any]] = {}
    for workflow in workflows:
        enabled = bool(workflow.get("enabled", False))
        is_available = bool(workflow.get("is_available", False))
        if not enabled:
            availability = "disabled"
        elif is_available:
            availability = "ready"
        else:
            availability = "blocked"
        statuses[str(workflow["name"])] = {
            **workflow,
            "availability": availability,
            "missing_tools": list(workflow.get("missing_tools", [])),
            "missing_skills": list(workflow.get("missing_skills", [])),
        }
    return statuses



def _workflow_replay_recommended_actions(workflow_status: dict[str, Any] | None) -> list[dict[str, Any]]:
    from src.api import workflows as _wf
    if workflow_status is None:
        return []
    actions: list[dict[str, Any]] = []
    if not bool(workflow_status.get("enabled", False)):
        actions.append({
            "type": "toggle_workflow",
            "label": "Enable workflow",
            "name": workflow_status["name"],
            "enabled": True,
        })
    for skill_name in workflow_status.get("missing_skills", []) or []:
        actions.append({
            "type": "toggle_skill",
            "label": f"Enable {skill_name}",
            "name": skill_name,
            "enabled": True,
        })
    current_tool_mode = _wf.get_current_tool_policy_mode()
    for tool_name in workflow_status.get("missing_tools", []) or []:
        suggested_mode = _recommended_tool_policy_mode(
            current_mode=current_tool_mode,
            blocked_reason=None,
        )
        if suggested_mode is None:
            continue
        actions.append({
            "type": "set_tool_policy",
            "label": f"Allow {tool_name}",
            "mode": suggested_mode,
        })
    if not actions:
        actions.append({
            "type": "open_settings",
            "label": "Open settings",
            "target": "workflows",
        })
    return actions



def _step_recovery_recommended_actions(
    *,
    step: dict[str, Any],
    workflow_status: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    from src.api import workflows as _wf
    actions = _workflow_replay_recommended_actions(workflow_status)
    step_tool = str(step.get("tool") or "")
    missing_tools = workflow_status.get("missing_tools") if isinstance(workflow_status, dict) else []
    if not isinstance(missing_tools, list):
        missing_tools = []
    step_requires_policy_repair = (
        step_tool
        and step_tool != "unknown"
        and isinstance(workflow_status, dict)
        and str(workflow_status.get("availability") or "") == "blocked"
        and step_tool in {str(tool) for tool in missing_tools}
    )
    if step_requires_policy_repair:
        current_tool_mode = _wf.get_current_tool_policy_mode()
        suggested_mode = _recommended_tool_policy_mode(
            current_mode=current_tool_mode,
            blocked_reason=None,
        )
        if suggested_mode is not None:
            actions.append({
                "type": "set_tool_policy",
                "label": f"Allow {step_tool}",
                "mode": suggested_mode,
            })
    seen: set[tuple[str, str | None, str | None]] = set()
    deduped: list[dict[str, Any]] = []
    for action in actions:
        key = (
            str(action.get("type") or ""),
            str(action.get("name")) if action.get("name") is not None else None,
            str(action.get("mode")) if action.get("mode") is not None else None,
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(action)
    return deduped



def _step_recovery_hint(step: dict[str, Any]) -> str | None:
    step_tool = str(step.get("tool") or "step")
    error_kind = str(step.get("error_kind") or "").strip()
    error_summary = str(step.get("error_summary") or "").strip()
    if error_kind or error_summary:
        base = error_summary or error_kind.replace("_", " ")
        return f"{step_tool} failed and needs repair before replay"
    return f"Review {step_tool} inputs and retry this step"



def _resume_checkpoint_label(*, approvals: list[dict[str, Any]], continued_error_steps: list[str]) -> str | None:
    if approvals:
        return "Approval gate"
    if continued_error_steps:
        return "Retry failed step"
    return None



def _timeline_entries_for_run(
    run: dict[str, Any],
    *,
    approvals: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    entries = [
        {
            "kind": "workflow_started",
            "at": run["started_at"],
            "summary": "Workflow started",
        }
    ]
    for step in run.get("step_records", []) or []:
        if not isinstance(step, dict):
            continue
        step_id = str(step.get("id") or "step")
        step_tool = str(step.get("tool") or "tool")
        step_status = str(step.get("status") or "succeeded")
        result_summary = str(step.get("result_summary") or "").strip()
        entries.append({
            "kind": f"workflow_step_{step_status}",
            "at": step.get("completed_at") or step.get("started_at") or run["updated_at"],
            "summary": (
                f"{step_id} ({step_tool}) {step_status.replace('_', ' ')}"
                + (f" · {result_summary}" if result_summary else "")
            ),
            "step_id": step_id,
            "step_tool": step_tool,
            "result_summary": result_summary,
            "error_kind": step.get("error_kind"),
            "error_summary": step.get("error_summary"),
            "duration_ms": step.get("duration_ms"),
        })
    for approval in approvals:
        entries.append({
            "kind": "approval_pending",
            "at": approval.get("created_at") or run["updated_at"],
            "summary": approval.get("summary")
            or f"Approval pending for {run['workflow_name']}",
            "approval_id": approval.get("id"),
            "risk_level": approval.get("risk_level"),
        })
    status = str(run["status"])
    entries.append({
        "kind": f"workflow_{status}",
        "at": run["updated_at"],
        "summary": run["summary"],
    })
    return entries



async def _list_workflow_runs(
    *,
    limit: int,
    session_id: str | None,
    events: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    from src.api import workflows as _wf
    if events is None:
        events = await audit_repository.list_events(limit=max(limit * 6, 30), session_id=session_id)
    workflow_events = [
        event for event in events
        if isinstance(event.get("tool_name"), str) and str(event["tool_name"]).startswith("workflow_")
    ]
    workflow_events.sort(key=lambda item: item.get("created_at", ""))
    pending_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    completed: list[dict[str, Any]] = []
    pending_approvals = await _wf.approval_repository.list_pending(session_id=session_id, limit=100)
    workflow_statuses = _workflow_runtime_statuses()
    workflow_runtime_contexts = _workflow_runtime_approval_contexts()
    pending_by_signature: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for approval in pending_approvals:
        tool_name = str(approval.get("tool_name") or "")
        approval_session_id = approval.get("session_id")
        pending_by_signature[
            _approval_projection_key(
                session_id=approval_session_id if isinstance(approval_session_id, str) else None,
                tool_name=tool_name,
                fingerprint=str(approval.get("fingerprint") or ""),
            )
        ].append(approval)
    session_titles = {
        str(session["id"]): str(session.get("title") or "Untitled session")
        for session in await session_manager.list_sessions()
        if isinstance(session, dict) and session.get("id")
    }

    for event in workflow_events:
        details = _as_record(event.get("details"))
        tool_name = str(event.get("tool_name") or "workflow")
        key = _workflow_projection_key(event, details)
        event_projection_key = key
        run_fingerprint = _workflow_event_fingerprint(tool_name, details)
        if event.get("event_type") == "tool_call":
            arguments = _as_record(details.get("arguments")) or None
            pending_by_key[key].append({
                "id": event["id"],
                "tool_name": tool_name,
                "workflow_name": str(details.get("workflow_name") or _workflow_name_from_tool(tool_name)),
                "session_id": event.get("session_id"),
                "run_fingerprint": run_fingerprint,
                "status": "running",
                "started_at": event["created_at"],
                "updated_at": event["created_at"],
                "summary": event.get("summary") or "",
                "step_tools": [],
                "step_records": [],
                "checkpoint_step_ids": [],
                "last_completed_step_id": None,
                "artifact_paths": _extract_artifact_paths(arguments),
                "continued_error_steps": [],
                "arguments": arguments,
                **_workflow_identity_fields({**details, "arguments": arguments}),
                "approval_context": _normalize_approval_context(
                    details.get("approval_context"),
                    workflow_name=str(details.get("workflow_name") or _workflow_name_from_tool(tool_name)),
                ),
            })
            continue

        run_queue = pending_by_key.get(key, [])
        run_discriminator = _workflow_run_discriminator(details)
        if not run_queue and run_discriminator is not None:
            legacy_key = build_workflow_run_identity(
                event.get("session_id") if isinstance(event.get("session_id"), str) else None,
                tool_name,
                run_fingerprint,
            )
            legacy_queue = pending_by_key.get(legacy_key, [])
            legacy_index = next(
                (
                    index
                    for index, pending_run in enumerate(legacy_queue)
                    if str(pending_run.get("id") or "") == run_discriminator
                ),
                None,
            )
            if legacy_index is not None:
                key = legacy_key
                run_queue = pending_by_key.get(legacy_key, [])
                run = run_queue.pop(legacy_index)
            else:
                run = None
        else:
            run = None
        if not run_queue and run_fingerprint == "none":
            prefix = _workflow_projection_prefix(
                event.get("session_id") if isinstance(event.get("session_id"), str) else None,
                tool_name,
            )
            fallback_key = next(
                (
                    pending_key for pending_key, queue in pending_by_key.items()
                    if pending_key.startswith(prefix) and queue
                ),
                None,
            )
            if fallback_key is not None:
                key = fallback_key
                run_queue = pending_by_key.get(fallback_key, [])
        if run is None:
            run = run_queue.pop(0) if run_queue else {
            "id": event["id"],
            "tool_name": tool_name,
            "workflow_name": str(details.get("workflow_name") or _workflow_name_from_tool(tool_name)),
            "session_id": event.get("session_id"),
            "run_fingerprint": run_fingerprint,
            "status": "running",
            "started_at": event["created_at"],
            "updated_at": event["created_at"],
            "summary": event.get("summary") or "",
            "step_tools": [],
            "step_records": [],
            "checkpoint_step_ids": [],
            "last_completed_step_id": None,
            "artifact_paths": [],
            "continued_error_steps": [],
            "arguments": _as_record(details.get("arguments")) or None,
            **_workflow_identity_fields({**details, "arguments": _as_record(details.get("arguments")) or None}),
            "approval_context": _normalize_approval_context(
                details.get("approval_context"),
                workflow_name=str(details.get("workflow_name") or _workflow_name_from_tool(tool_name)),
            ),
            }
        if not run_queue and key in pending_by_key:
            pending_by_key.pop(key, None)

        artifact_paths = list(run.get("artifact_paths", []))
        for path in details.get("artifact_paths") or []:
            if isinstance(path, str) and path.strip() and path not in artifact_paths:
                artifact_paths.append(path)
        for path in _extract_artifact_paths(details.get("arguments")):
            if path not in artifact_paths:
                artifact_paths.append(path)

        for field_name, field_value in _workflow_identity_fields({**details, "arguments": details.get("arguments")}).items():
            if run.get(field_name) is None:
                run[field_name] = field_value

        workflow_meta = _wf.workflow_manager.get_tool_metadata(tool_name) or {}
        workflow_status = workflow_statuses.get(str(run["workflow_name"]))
        # Pending approvals remain display data until one receipt carries the
        # complete canonical identity.  List ordering cannot select recovery
        # authority.
        run["run_identity"] = event_projection_key
        approval_key = _workflow_run_approval_key(run)
        approvals = pending_by_signature.get(approval_key, [])
        try:
            unique_approval = _workflow_unique_approval(run, approvals) if approvals else None
            recovery_approvals = [unique_approval] if unique_approval is not None else []
        except HTTPException:
            recovery_approvals = []
        recorded_approval_context = (
            _normalize_approval_context(
                details.get("approval_context"),
                workflow_name=str(run["workflow_name"]),
            )
            or _normalize_approval_context(
                run.get("approval_context"),
                workflow_name=str(run["workflow_name"]),
            )
        )
        current_approval_context = _workflow_current_approval_context(
            workflow_name=str(run["workflow_name"]),
            workflow_meta={
                **workflow_meta,
                "approval_context": workflow_runtime_contexts.get(tool_name)
                or workflow_meta.get("approval_context"),
            },
        )
        effective_approval_context = recorded_approval_context or current_approval_context
        approval_context_mismatch = bool(
            recorded_approval_context is not None
            and recorded_approval_context != current_approval_context
        )
        approval_context_missing_for_protected_surface = bool(
            recorded_approval_context is None
            and approval_context_requires_tracked_lineage(current_approval_context)
        )
        trust_boundary = _workflow_trust_boundary_payload(
            workflow_name=str(run["workflow_name"]),
            recorded_approval_context=recorded_approval_context,
            current_approval_context=current_approval_context,
            approval_context_mismatch=approval_context_mismatch,
            approval_context_missing_for_protected_surface=approval_context_missing_for_protected_surface,
        )

        run.update({
            "status": "failed" if event.get("event_type") == "tool_failed" else "succeeded",
            "updated_at": event["created_at"],
            "summary": event.get("summary") or run.get("summary") or "",
            "step_tools": [
                value for value in details.get("step_tools", [])
                if isinstance(value, str)
            ] or run.get("step_tools", []),
            "step_records": [
                value for value in details.get("step_records", [])
                if isinstance(value, dict)
            ] or run.get("step_records", []),
            "checkpoint_step_ids": [
                value for value in details.get("checkpoint_step_ids", [])
                if isinstance(value, str)
            ] or run.get("checkpoint_step_ids", []),
            "last_completed_step_id": (
                str(details.get("last_completed_step_id"))
                if details.get("last_completed_step_id") is not None
                else run.get("last_completed_step_id")
            ),
            "artifact_paths": artifact_paths,
            "continued_error_steps": [
                value for value in details.get("continued_error_steps", [])
                if isinstance(value, str)
            ] or run.get("continued_error_steps", []),
            "runtime_profile": (
                str(details.get("runtime_profile"))
                if details.get("runtime_profile") is not None
                else workflow_meta.get("runtime_profile", "")
            ),
            "output_surface": (
                str(details.get("output_surface"))
                if details.get("output_surface") is not None
                else workflow_meta.get("output_surface", "")
            ),
            "canvas_output": (
                details.get("canvas_output")
                if isinstance(details.get("canvas_output"), dict)
                else run.get("canvas_output")
            ),
            "checkpoint_context_available": bool(
                details.get("checkpoint_context_available")
                or isinstance(details.get("checkpoint_context"), dict)
            ),
            "approval_context": effective_approval_context,
            "recorded_approval_context": recorded_approval_context,
            "current_approval_context": current_approval_context,
            "approval_context_mismatch": approval_context_mismatch,
            "trust_boundary": trust_boundary,
            "risk_level": (
                str(effective_approval_context.get("risk_level"))
                if effective_approval_context is not None
                else workflow_meta.get("risk_level", "high")
            ),
            "execution_boundaries": (
                list(effective_approval_context.get("execution_boundaries", []))
                if effective_approval_context is not None
                else workflow_meta.get("execution_boundaries", ["unknown"])
            ),
            "accepts_secret_refs": (
                bool(effective_approval_context.get("accepts_secret_refs", False))
                if effective_approval_context is not None
                else bool(workflow_meta.get("accepts_secret_refs", False))
            ),
            "pending_approval_count": len(approvals),
            "pending_approval_ids": [approval["id"] for approval in approvals],
            "pending_approvals": approvals,
            "availability": (
                workflow_status.get("availability", "unknown")
                if workflow_status is not None
                else "unknown"
            ),
            "replay_inputs": run.get("arguments") or {},
            "parameter_schema": (
                workflow_status.get("inputs", {})
                if workflow_status is not None and isinstance(workflow_status.get("inputs"), dict)
                else {}
            ),
            "replay_recommended_actions": _workflow_replay_recommended_actions(workflow_status),
        })
        step_records = run.get("step_records") or []
        if isinstance(step_records, list):
            for step in step_records:
                if not isinstance(step, dict):
                    continue
                step["recovery_actions"] = _step_recovery_recommended_actions(
                    step=step,
                    workflow_status=workflow_status,
                )
                step["recovery_hint"] = _step_recovery_hint(step)
                step["is_recoverable"] = bool(step["recovery_actions"])
        replay_allowed, replay_block_reason = _workflow_replay_policy(
            availability=str(run["availability"]),
            risk_level=str(run["risk_level"]),
            execution_boundaries=list(run["execution_boundaries"]),
            accepts_secret_refs=bool(run["accepts_secret_refs"]),
            pending_approval_count=len(approvals),
            approval_context_mismatch=bool(run.get("approval_context_mismatch")),
            approval_context_missing_for_protected_surface=approval_context_missing_for_protected_surface,
        )
        repair_surface_allowed = _workflow_repair_surface_allowed(
            replay_block_reason=replay_block_reason,
        )
        if not repair_surface_allowed:
            run["replay_recommended_actions"] = []
            if isinstance(step_records, list):
                for step in step_records:
                    if not isinstance(step, dict):
                        continue
                    step["recovery_actions"] = []
                    step["recovery_hint"] = None
                    step["is_recoverable"] = False
        run_identity = event_projection_key
        lineage = _workflow_branch_lineage(
            run_identity=run_identity,
            details=details,
            approvals=recovery_approvals,
            continued_error_steps=list(run.get("continued_error_steps", [])),
        )
        resume_surface_allowed = _workflow_resume_surface_allowed(
            replay_block_reason=replay_block_reason,
        )
        resume_from_step = (
            (
                "approval_gate"
                if recovery_approvals
                else (run["continued_error_steps"][0] if run.get("continued_error_steps") else None)
            )
            if resume_surface_allowed
            else None
        )
        retry_from_step_draft = (
            _workflow_retry_from_step_draft(
                str(run["workflow_name"]),
                step_id=str(run["continued_error_steps"][0]),
                arguments=run.get("arguments"),
                parent_run_identity=run_identity,
                root_run_identity=str(lineage.get("root_run_identity") or run_identity),
                branch_kind="retry_failed_step",
                branch_depth=int(lineage.get("branch_depth") or 0) + 1,
            )
            if resume_surface_allowed
            and replay_allowed
            and run.get("continued_error_steps")
            and (
                bool(run.get("checkpoint_context_available"))
                or (
                    isinstance(run.get("step_records"), list)
                    and run.get("step_records")
                    and str(run["continued_error_steps"][0]) == str(run["step_records"][0].get("id") or "")
                )
            )
            else None
        )
        run.update({
            "thread_id": run.get("session_id"),
            "thread_label": (
                session_titles.get(str(run["session_id"]))
                if run.get("session_id")
                else None
            ),
            "thread_source": "session" if run.get("session_id") else "ambient",
            "replay_allowed": replay_allowed,
            "replay_block_reason": replay_block_reason,
            "replay_draft": (
                _workflow_replay_draft(str(run["workflow_name"]), run.get("arguments"))
                if replay_allowed
                else None
            ),
            "resume_from_step": resume_from_step,
            "retry_from_step_draft": retry_from_step_draft,
            "resume_checkpoint_label": _resume_checkpoint_label(
                approvals=recovery_approvals,
                continued_error_steps=list(run.get("continued_error_steps", [])),
            ) if resume_surface_allowed else None,
            "approval_recovery_message": _workflow_recovery_message(
                workflow_name=str(run["workflow_name"]),
                trust_boundary=trust_boundary,
                pending_approval_count=len(approvals),
                availability=str(run["availability"]),
            ),
            "thread_continue_message": (
                recovery_approvals[0].get("resume_message")
                if recovery_approvals
                and isinstance(recovery_approvals[0], dict)
                and _workflow_continue_message_allowed(
                    replay_block_reason=replay_block_reason,
                    approval_context=current_approval_context,
                )
                else None
            ),
            "run_identity": run_identity,
            "artifact_registry": artifact_records_from_paths(
                list(run.get("artifact_paths", [])),
                producer=f"workflow:{run['workflow_name']}",
                run_id=run_identity,
                session_id=run.get("session_id") if isinstance(run.get("session_id"), str) else None,
                trust_boundary=trust_boundary,
                recovery_hint="Replay or resume the workflow from operator recovery controls before replacing this artifact.",
            ),
            "timeline": _timeline_entries_for_run(run, approvals=approvals),
            "failed_step_tool": (
                next(
                    (
                        str(step.get("tool") or "")
                        for step in run.get("step_records", []) or []
                        if isinstance(step, dict)
                        and str(step.get("id") or "") in set(run.get("continued_error_steps", []))
                    ),
                    None,
                )
            ),
            **lineage,
        })
        if resume_surface_allowed:
            run["checkpoint_candidates"] = _workflow_checkpoint_candidates(run, approvals=recovery_approvals)
            run["resume_plan"] = _wf._workflow_resume_plan(run, approvals=recovery_approvals)
        else:
            run["checkpoint_candidates"] = []
            run["resume_plan"] = None
        completed.append(run)

    for run_queue in pending_by_key.values():
        for run in run_queue:
            workflow_meta = _wf.workflow_manager.get_tool_metadata(str(run["tool_name"])) or {}
            workflow_status = workflow_statuses.get(str(run["workflow_name"]))
            run_identity = build_workflow_run_identity(
                run.get("session_id") if isinstance(run.get("session_id"), str) else None,
                str(run["tool_name"]),
                str(run.get("run_fingerprint") or "none"),
                run_discriminator=(
                    str(run.get("id"))
                    if isinstance(run.get("id"), str) and str(run.get("id")).strip()
                    else None
                ),
            )
            run["run_identity"] = run_identity
            approval_key = _workflow_run_approval_key(run)
            approvals = pending_by_signature.get(approval_key, [])
            try:
                unique_approval = _workflow_unique_approval(run, approvals) if approvals else None
                recovery_approvals = [unique_approval] if unique_approval is not None else []
            except HTTPException:
                recovery_approvals = []
            recorded_approval_context = _normalize_approval_context(
                run.get("approval_context"),
                workflow_name=str(run["workflow_name"]),
            )
            current_approval_context = _workflow_current_approval_context(
                workflow_name=str(run["workflow_name"]),
                workflow_meta={
                    **workflow_meta,
                    "approval_context": workflow_runtime_contexts.get(str(run["tool_name"]))
                    or workflow_meta.get("approval_context"),
                },
            )
            effective_approval_context = recorded_approval_context or current_approval_context
            approval_context_mismatch = bool(
                recorded_approval_context is not None
                and recorded_approval_context != current_approval_context
            )
            approval_context_missing_for_protected_surface = bool(
                recorded_approval_context is None
                and approval_context_requires_tracked_lineage(current_approval_context)
            )
            trust_boundary = _workflow_trust_boundary_payload(
                workflow_name=str(run["workflow_name"]),
                recorded_approval_context=recorded_approval_context,
                current_approval_context=current_approval_context,
                approval_context_mismatch=approval_context_mismatch,
                approval_context_missing_for_protected_surface=approval_context_missing_for_protected_surface,
            )
            run.update({
                "approval_context": effective_approval_context,
                "recorded_approval_context": recorded_approval_context,
                "current_approval_context": current_approval_context,
                "approval_context_mismatch": approval_context_mismatch,
                "trust_boundary": trust_boundary,
                "checkpoint_context_available": bool(run.get("checkpoint_context_available")),
                "risk_level": (
                    str(effective_approval_context.get("risk_level"))
                    if effective_approval_context is not None
                    else workflow_meta.get("risk_level", "high")
                ),
                "execution_boundaries": (
                    list(effective_approval_context.get("execution_boundaries", []))
                    if effective_approval_context is not None
                    else workflow_meta.get("execution_boundaries", ["unknown"])
                ),
                "accepts_secret_refs": (
                    bool(effective_approval_context.get("accepts_secret_refs", False))
                    if effective_approval_context is not None
                    else bool(workflow_meta.get("accepts_secret_refs", False))
                ),
                "status": "awaiting_approval" if len(approvals) > 0 else "running",
                "pending_approval_count": len(approvals),
                "pending_approval_ids": [approval["id"] for approval in approvals],
                "pending_approvals": approvals,
                "availability": (
                    workflow_status.get("availability", "unknown")
                    if workflow_status is not None
                    else "unknown"
                ),
                "replay_inputs": run.get("arguments") or {},
                "checkpoint_step_ids": list(run.get("checkpoint_step_ids", [])),
                "last_completed_step_id": run.get("last_completed_step_id"),
                "parameter_schema": (
                    workflow_status.get("inputs", {})
                    if workflow_status is not None and isinstance(workflow_status.get("inputs"), dict)
                    else {}
                ),
                "replay_recommended_actions": _workflow_replay_recommended_actions(workflow_status),
            })
            step_records = run.get("step_records") or []
            if isinstance(step_records, list):
                for step in step_records:
                    if not isinstance(step, dict):
                        continue
                    step["recovery_actions"] = _step_recovery_recommended_actions(
                        step=step,
                        workflow_status=workflow_status,
                    )
                    step["recovery_hint"] = _step_recovery_hint(step)
                    step["is_recoverable"] = bool(step["recovery_actions"])
            replay_allowed, replay_block_reason = _workflow_replay_policy(
                availability=str(run["availability"]),
                risk_level=str(run["risk_level"]),
                execution_boundaries=list(run["execution_boundaries"]),
                accepts_secret_refs=bool(run["accepts_secret_refs"]),
                pending_approval_count=len(approvals),
                approval_context_mismatch=bool(run.get("approval_context_mismatch")),
                approval_context_missing_for_protected_surface=approval_context_missing_for_protected_surface,
            )
            repair_surface_allowed = _workflow_repair_surface_allowed(
                replay_block_reason=replay_block_reason,
            )
            if not repair_surface_allowed:
                run["replay_recommended_actions"] = []
                if isinstance(step_records, list):
                    for step in step_records:
                        if not isinstance(step, dict):
                            continue
                        step["recovery_actions"] = []
                        step["recovery_hint"] = None
                        step["is_recoverable"] = False
            lineage = _workflow_branch_lineage(
                run_identity=run_identity,
                details={},
                approvals=recovery_approvals,
                continued_error_steps=list(run.get("continued_error_steps", [])),
            )
            resume_surface_allowed = _workflow_resume_surface_allowed(
                replay_block_reason=replay_block_reason,
            )
            resume_from_step = (
                (
                    "approval_gate"
                    if recovery_approvals
                    else (run["continued_error_steps"][0] if run.get("continued_error_steps") else None)
                )
                if resume_surface_allowed
                else None
            )
            retry_from_step_draft = (
                _workflow_retry_from_step_draft(
                    str(run["workflow_name"]),
                    step_id=str(run["continued_error_steps"][0]),
                    arguments=run.get("arguments"),
                    parent_run_identity=run_identity,
                    root_run_identity=str(lineage.get("root_run_identity") or run_identity),
                    branch_kind="retry_failed_step",
                    branch_depth=int(lineage.get("branch_depth") or 0) + 1,
                )
                if resume_surface_allowed
                and replay_allowed
                and run.get("continued_error_steps")
                and (
                    bool(run.get("checkpoint_context_available"))
                    or (
                        isinstance(run.get("step_records"), list)
                        and run.get("step_records")
                        and str(run["continued_error_steps"][0]) == str(run["step_records"][0].get("id") or "")
                    )
                )
                else None
            )
            run.update({
                "thread_id": run.get("session_id"),
                "thread_label": (
                    session_titles.get(str(run["session_id"]))
                    if run.get("session_id")
                    else None
                ),
                "thread_source": "session" if run.get("session_id") else "ambient",
                "replay_allowed": replay_allowed,
                "replay_block_reason": replay_block_reason,
                "replay_draft": (
                    _workflow_replay_draft(str(run["workflow_name"]), run.get("arguments"))
                    if replay_allowed
                    else None
                ),
                "resume_from_step": resume_from_step,
                "retry_from_step_draft": retry_from_step_draft,
                "resume_checkpoint_label": _resume_checkpoint_label(
                    approvals=recovery_approvals,
                    continued_error_steps=list(run.get("continued_error_steps", [])),
                ) if resume_surface_allowed else None,
                "approval_recovery_message": _workflow_recovery_message(
                    workflow_name=str(run["workflow_name"]),
                    trust_boundary=trust_boundary,
                    pending_approval_count=len(approvals),
                    availability=str(run["availability"]),
                ),
                "thread_continue_message": (
                    recovery_approvals[0].get("resume_message")
                    if recovery_approvals
                    and isinstance(recovery_approvals[0], dict)
                    and _workflow_continue_message_allowed(
                        replay_block_reason=replay_block_reason,
                        approval_context=current_approval_context,
                    )
                    else None
                ),
                "run_identity": run_identity,
                "artifact_registry": artifact_records_from_paths(
                    list(run.get("artifact_paths", [])),
                    producer=f"workflow:{run['workflow_name']}",
                    run_id=run_identity,
                    session_id=run.get("session_id") if isinstance(run.get("session_id"), str) else None,
                    trust_boundary=trust_boundary,
                    recovery_hint="Replay or resume the workflow from operator recovery controls before replacing this artifact.",
                ),
                "timeline": _timeline_entries_for_run(run, approvals=approvals),
                "failed_step_tool": (
                    next(
                        (
                            str(step.get("tool") or "")
                            for step in run.get("step_records", []) or []
                            if isinstance(step, dict)
                            and str(step.get("id") or "") in set(run.get("continued_error_steps", []))
                        ),
                        None,
                    )
                ),
                **lineage,
            })
            if resume_surface_allowed:
                run["checkpoint_candidates"] = _workflow_checkpoint_candidates(run, approvals=recovery_approvals)
                run["resume_plan"] = _wf._workflow_resume_plan(run, approvals=recovery_approvals)
            else:
                run["checkpoint_candidates"] = []
                run["resume_plan"] = None
            completed.append(run)

    try:
        durable_runs = await workflow_state_repository.list_runs(limit=limit, session_id=session_id)
    except Exception:
        durable_runs = []
    try:
        # Schema-v2 rows and their checkpoint/effect ledgers are owned by the
        # typed repository.  Keep the legacy query for compatibility, then
        # let the canonical projection replace any same-identity legacy view.
        typed_runs = await _wf.durable_job_repository.list_jobs(limit=limit, session_id=session_id)
    except Exception:
        typed_runs = []
    durable_runs.extend(run for run in typed_runs if run.get("job_kind") != "forgejo_issue_title_v1")
    completed_by_identity = {
        str(run.get("run_identity") or run.get("id")): run
        for run in completed
        if run.get("run_identity") or run.get("id")
    }
    for durable_run in durable_runs:
        is_typed = _is_typed_workflow_run(durable_run)
        if is_typed:
            durable_run = _canonical_workflow_projection_input(durable_run) or durable_run
            # Typed rows do not own approval rows, but their operator-facing
            # projection must carry the exact pending approval receipts that
            # can authorize recovery. Join by the durable session/tool/
            # fingerprint key; identity matching below remains authoritative.
            typed_approval_key = _workflow_run_approval_key(durable_run)
            typed_approvals = pending_by_signature.get(typed_approval_key, [])
            durable_run["pending_approvals"] = typed_approvals
            durable_run["pending_approval_ids"] = [
                str(approval.get("id") or "").strip()
                for approval in typed_approvals
                if str(approval.get("id") or "").strip()
            ]
            durable_run["pending_approval_count"] = len(typed_approvals)
        run_identity = str(durable_run.get("run_identity") or durable_run.get("id"))
        if not run_identity:
            continue
        existing = completed_by_identity.get(run_identity, {})
        audit_projection_available = bool(existing)
        durable_only_replay_allowed = False
        durable_only_replay_block_reason = "durable_projection_missing"
        merged = {
            **existing,
            **durable_run,
            "status": durable_run.get("status") or existing.get("status"),
            "availability": existing.get("availability") or (
                durable_run.get("availability") if is_typed else "audit_projection_missing"
            ),
            "checkpoint_candidates": existing.get("checkpoint_candidates") or (
                _workflow_checkpoint_candidates(durable_run, approvals=[])
                if is_typed and durable_run.get("checkpoint_context_available")
                else []
            ),
            "resume_plan": existing.get("resume_plan") if not is_typed else None,
            "replay_allowed": (
                durable_run.get("replay_allowed", durable_only_replay_allowed)
                if is_typed
                else (
                    existing.get("replay_allowed", durable_only_replay_allowed)
                    if audit_projection_available
                    else durable_only_replay_allowed
                )
            ),
            "replay_block_reason": (
                durable_run.get("replay_block_reason")
                if is_typed
                else (
                    existing.get("replay_block_reason")
                    if audit_projection_available
                    else durable_only_replay_block_reason
                )
            ),
            "state_source": "durable_workflow_state",
            "audit_projection_available": audit_projection_available or is_typed,
        }
        completed_by_identity[run_identity] = merged
    completed = list(completed_by_identity.values())

    completed.sort(
        key=lambda item: datetime.fromisoformat(str(item["updated_at"]).replace("Z", "+00:00")),
        reverse=True,
    )
    return completed[:limit]

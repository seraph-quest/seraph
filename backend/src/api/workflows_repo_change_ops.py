"""Repo-change approval execution, preview, cancel, and restart-recovery orchestration."""

from collections.abc import Mapping
import asyncio
from datetime import (
    datetime,
    timedelta,
    timezone,
)
import hashlib
import json
from pathlib import Path
import tempfile
from typing import Any
from fastapi import HTTPException
from sqlmodel import col, select
from config.settings import settings
from src.approval.repository import fingerprint_tool_call
from src.auth.service import AuthenticatedOperator
from src.db.engine import get_session
from src.db.models import RepoRepairProposal as RepoRepairProposalRow
from src.execution.repo_sandbox import (
    RepoSandboxError,
    RepoSandboxJob,
    limits_digest,
)
from src.workflows.job_runtime import (
    DurableJobIdentity,
    DurableJobSpec,
    DurableJobError,
    DurableJobLeaseError,
    DurableJobTransitionError,
)
from src.work_board.repository import WorkBoardOwner

from src.api.workflows_models import RepoChangePreviewRequest
from src.api.workflows_projections import _WORKFLOW_SAFE_ARTIFACT_DIGEST_RE
from src.api.workflows_repo_change import (
    _REPO_CHANGE_APPROVAL_TTL_SECONDS,
    _REPO_CHANGE_CAPABILITY_VERSION,
    _REPO_CHANGE_JOB_KIND,
    _REPO_CHANGE_JOB_TTL_SECONDS,
    _REPO_CHANGE_RECOVERY_LEASE,
    _REPO_CHANGE_SERVICE_LEASE,
    _build_repo_repair_executor_for_authority,
    _execute_repo_change_claimed,
    _preflight_approved_executor_for_cleanup,
    _record_repo_change_goal_outcome,
    _repo_change_dispatch_checkpoint,
    _repo_change_dispatch_contract,
    _repo_change_dispatch_reserved,
    _repo_change_error_code,
    _repo_change_execution_authority,
    _repo_change_job_id,
    _repo_change_local_finalize_pending,
    _repo_change_patch_read_blocked,
    _repo_change_reconcile_verified_local_result,
    _repo_change_recovery_authority,
    _repo_change_repository_ref_for_compare,
    _repo_change_reserve_cancel_cleanup,
    _repo_change_safe_relative,
    _repo_change_settle_cancelled_sandbox,
    _repo_change_settle_reserved_cancel,
    _repo_change_terminal_action,
    _repo_change_track_sandbox_call,
    _repo_change_workspace_root,
    _repo_change_write_artifact,
    _repo_repair_error,
    _require_repository_capability_http,
    _validate_repo_test_args,
)

async def _run_repo_change_after_approval(*, job: dict[str, Any], operator: Any, approval_id: str) -> dict[str, Any]:
    # #1328: before the approval is consumed or the job claimed; the job stays resumable.
    from src.api import workflows as _wf
    _require_repository_capability_http()
    current = await _wf.durable_job_repository.get_job(str(job["job_id"]))
    if current is None:
        raise HTTPException(status_code=404, detail={"code": "repo_change_job_not_found"})
    authority = current.get("declared_authority") or {}
    if not isinstance(authority, dict):
        raise HTTPException(status_code=409, detail={"code": "repo_change_authority_corrupt"})
    approval = await _wf.approval_repository.get(approval_id)
    if approval is None or str(getattr(approval, "status", "")) != "approved":
        raise HTTPException(status_code=409, detail={"code": "approval_not_current"})
    try:
        details = json.loads(getattr(approval, "details_json", None) or "{}")
    except (TypeError, ValueError):
        details = {}
    if not isinstance(details, dict):
        raise HTTPException(status_code=409, detail={"code": "approval_binding_corrupt"})
    expires_at = details.get("approval_expires_at", details.get("expires_at"))
    approval_expires_at = getattr(approval, "expires_at", None)
    if expires_at is None and approval_expires_at is not None:
        expires_at = approval_expires_at.timestamp()
    try:
        if expires_at is None:
            raise TypeError("approval expiry missing")
        expires_at = float(expires_at)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=409, detail={"code": "approval_expiry_invalid"}) from exc
    operator_principal_id = str(operator.principal.principal_id)
    operator_session_id = str(operator.session_id)
    receipt = {
        "status": "approved", "authenticated": True,
        "operator_principal_id": operator_principal_id, "operator_session_id": operator_session_id,
        "owner_kind": current["owner"]["kind"], "owner_principal_id": current["owner"]["principal_id"],
        "service_id": current["owner"].get("service_id"), "approval_id": approval_id,
        "authority_digest": current.get("authority_digest"), "goal_id": current.get("goal_id"),
        "goal_revision": current.get("goal_revision"), "plan_revision": current.get("plan_revision"),
        "capability_version": current.get("capability_version"), "budget_microusd": 0,
        "budget_digest": current.get("budget_digest"), "expires_at": expires_at,
    }
    # #1328: decided again as the last step before the approval is consumed and the
    # job claimed; past this point the change is admitted and launches.
    _require_repository_capability_http()
    try:
        resumed = await _wf.durable_job_repository.resume_approved_job(
            str(current["job_id"]), approval_receipt=receipt, approval_id=approval_id,
            authority_digest=str(current.get("authority_digest") or ""), goal_id=current.get("goal_id"),
            goal_revision=current.get("goal_revision"), plan_revision=current.get("plan_revision"),
            capability_version=str(current.get("capability_version") or ""), owner_kind=str(current["owner"]["kind"]),
            owner_principal_id=str(current["owner"]["principal_id"]), service_id=current["owner"].get("service_id"),
            budget_microusd=0, budget_digest=str(current.get("budget_digest") or ""),
            operator_principal_id=operator_principal_id, operator_session_id=operator_session_id,
            expires_at=expires_at, expected_revision=current.get("revision"),
        )
        queued_lease = resumed.get("lease") or {}
        claimed = await _wf.durable_job_repository.claim_job(
            str(current["job_id"]), owner=_REPO_CHANGE_SERVICE_LEASE,
            expected_revision=resumed.get("revision"), expected_fencing_token=queued_lease.get("fencing_token"),
            lease_seconds=int(authority.get("deadline_seconds", 180)) + 60,
        )
    except (DurableJobError, ValueError) as exc:
        raise HTTPException(status_code=409, detail={"code": "approval_resume_blocked", "reason": str(exc)}) from exc

    return await _execute_repo_change_claimed(
        current=current,
        authority=authority,
        claimed=claimed,
        approval_id=approval_id,
    )



async def _resolve_repo_repair_proposal(
    *,
    current: Mapping[str, Any],
    claimed: Mapping[str, Any],
    approval_id: str | None = None,
) -> tuple[RepoRepairProposalRow, dict[str, Any], Any]:
    """Resolve one approved repair proposal into the sandbox authority.

    This is deliberately separate from ``_resolve_repo_change_candidate``.
    Repair proposals are model-generated evidence bound to their own source
    packet, response, patch, and exact approval; a Guardian candidate or
    packet must never be manufactured for this capability.
    """
    from src.api import workflows as _wf

    raw_owner = current.get("owner")
    owner = raw_owner if isinstance(raw_owner, Mapping) else {}
    owner_principal_id = str(owner.get("principal_id") or "")
    owner_session_id = str(current.get("session_id") or current.get("operator_session_id") or "")
    job_id = str(current.get("job_id") or "")
    if not owner_principal_id or not owner_session_id or not job_id:
        raise HTTPException(status_code=409, detail={"code": "repair_authority_corrupt"})
    requested_approval_id = str(approval_id or "")
    async with get_session() as db:
        query = select(RepoRepairProposalRow).where(
            RepoRepairProposalRow.workflow_run_id == job_id,
            RepoRepairProposalRow.owner_principal_id == owner_principal_id,
            RepoRepairProposalRow.owner_session_id == owner_session_id,
        )
        if requested_approval_id:
            query = query.where(RepoRepairProposalRow.approval_id == requested_approval_id)
        proposal = (
            await db.execute(query.order_by(col(RepoRepairProposalRow.created_at).desc()).limit(1))
        ).scalar_one_or_none()
        if proposal is None:
            raise HTTPException(status_code=409, detail={"code": "repair_proposal_unavailable"})
        db.expunge(proposal)
    exact_approval_id = str(proposal.approval_id or requested_approval_id or "")
    if not exact_approval_id:
        raise HTTPException(status_code=409, detail={"code": "repair_approval_binding_missing"})
    approval = await _wf.approval_repository.get(exact_approval_id)
    if approval is None or str(getattr(approval, "status", "")) not in {"approved", "consumed"}:
        raise HTTPException(status_code=409, detail={"code": "approval_not_current"})
    if (
        str(getattr(approval, "owner_principal_id", "") or "") != owner_principal_id
        or str(getattr(approval, "operator_session_id", "") or "") != owner_session_id
    ):
        raise HTTPException(status_code=409, detail={"code": "approval_owner_mismatch"})
    from src.workflows.repo_repair import (
        RepoRepairService,
        _executor_preflight,
        _proposal_authority_payload,
        _sandbox_authority_payload,
    )

    try:
        resolved = await RepoRepairService(session_factory=get_session).resolve_proposal(
            proposal.proposal_id,
            owner=WorkBoardOwner(principal_id=owner_principal_id, session_id=owner_session_id),
            durable_job=current,
            approval=approval,
            expected_revision=int(proposal.revision),
        )
    except Exception as exc:
        mapped = _repo_repair_error(exc)
        raise mapped from exc
    authority = _proposal_authority_payload(resolved)
    # The shared sandbox runner consumes ``base_digest``.  Proposal rows use
    # the more explicit ``base_snapshot_digest`` name, so normalize it at the
    # server-owned handoff rather than making the runner infer a new authority
    # field from a caller projection.
    authority["base_digest"] = resolved.base_snapshot_digest
    reviewed_kind = str(
        _proposal_authority_payload(resolved).get("executor_kind") or "docker_rootless"
    )
    if reviewed_kind not in {"local", "docker_rootless", "docker_rootful"}:
        raise HTTPException(status_code=409, detail={"code": "repair_executor_authority_changed", "recovery_action": "create_fresh_repair", "operator_visible": True})
    try:
        sandbox = _wf.build_repo_repair_executor() if reviewed_kind != "docker_rootless" else _wf.RootlessDockerRepoSandbox()
    except Exception as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "repair_executor_unavailable", "recovery_action": "restore_executor_prerequisite", "operator_visible": True},
        ) from exc
    authority_projection = _proposal_authority_payload(resolved)
    reviewed_sandbox = {
        key: authority_projection.get(key)
        for key in authority_projection
        if key.startswith("sandbox_") or key in {
            "executor_kind",
            "executor_profile",
            "executor_posture_digest",
            "required_permissions",
            "local_host_execution_required",
        }
    }
    try:
        current_preflight = await asyncio.to_thread(_executor_preflight, sandbox, authority_projection)
    except Exception as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "repair_executor_preflight_blocked", "recovery_action": "restore_executor_prerequisite", "operator_visible": True},
        ) from exc
    if not bool(getattr(current_preflight, "ok", False)):
        raise HTTPException(
            status_code=409,
            detail={"code": "repair_executor_preflight_blocked", "recovery_action": "restore_executor_prerequisite", "operator_visible": True},
        )
    current_sandbox = _sandbox_authority_payload(sandbox, current_preflight)
    raw_durable_authority = current.get("declared_authority")
    durable_authority = raw_durable_authority if isinstance(raw_durable_authority, Mapping) else {}
    # Old repair jobs/proposals have no selectable-executor metadata.  They
    # remain bound to the historical rootless adapter and are not rejected
    # merely because the additive M4 posture fields are absent.
    if reviewed_sandbox and (
        any(current_sandbox.get(key) != value for key, value in reviewed_sandbox.items())
        or any(durable_authority.get(key) != reviewed_sandbox[key] for key in reviewed_sandbox)
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "repair_sandbox_authority_changed",
                "recovery_action": "create_fresh_repair",
                "operator_visible": True,
            },
        )
    now = datetime.now(timezone.utc)
    raw_deadline = current.get("deadline_at")
    if isinstance(raw_deadline, datetime):
        deadline = raw_deadline if raw_deadline.tzinfo is not None else raw_deadline.replace(tzinfo=timezone.utc)
    elif isinstance(raw_deadline, str) and raw_deadline.strip():
        try:
            deadline = datetime.fromisoformat(raw_deadline.replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=409, detail={"code": "repair_deadline_invalid", "recovery_action": "create_fresh_repair"})
    else:
        raise HTTPException(status_code=409, detail={"code": "repair_deadline_invalid", "recovery_action": "create_fresh_repair"})
    remaining_seconds = int((deadline - now).total_seconds())
    if remaining_seconds < 30:
        raise HTTPException(status_code=409, detail={"code": "repair_deadline_expired"})
    remaining_seconds = min(int(sandbox.limits.max_wall_seconds), remaining_seconds)  # type: ignore[union-attr]
    authority.update({
        "executor_kind": reviewed_kind,
        "executor_profile": reviewed_sandbox.get("executor_profile"),
        "executor_posture_digest": reviewed_sandbox.get("executor_posture_digest"),
        "required_permissions": list(reviewed_sandbox.get("required_permissions") or []),
        "local_host_execution_required": bool(reviewed_sandbox.get("local_host_execution_required")),
        "profile": reviewed_sandbox.get("sandbox_profile"),
        "limits_digest": reviewed_sandbox.get("sandbox_limits_digest"),
        "deadline_seconds": remaining_seconds,
        "deadline_at": deadline.astimezone(timezone.utc).isoformat(),
        "approval_id": exact_approval_id,
    })
    if reviewed_kind == "local":
        authority["image_digest"] = ""
    else:
        try:
            authority["image_digest"] = sandbox.validate_image_digest(str(reviewed_sandbox.get("sandbox_image_digest") or ""))  # type: ignore[union-attr]
        except RepoSandboxError as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "repair_executor_authority_changed", "recovery_action": "create_fresh_repair", "operator_visible": True},
            ) from exc
    return resolved, authority, approval



async def _resume_verified_repo_execution(
    *,
    proof_kind: str,
    current: Mapping[str, Any],
    claimed: Mapping[str, Any],
    approval_id: str | None = None,
    authority: Mapping[str, Any] | None = None,
    execution_deadline_at: str | None = None,
) -> dict[str, Any]:
    """Execute one explicitly discriminated repository proof.

    Keeping the discriminator at this boundary prevents repair proposals from
    accidentally entering the historical Guardian candidate resolver while
    allowing both capabilities to share the fixed sandbox/readback runner.
    """
    from src.api import workflows as _wf

    if proof_kind == "GuardianPacket":
        if not isinstance(authority, Mapping):
            raise DurableJobError("guardian_execution_authority_missing")
        return await _execute_repo_change_claimed(
            current=dict(current),
            authority=dict(authority),
            claimed=dict(claimed),
            approval_id=approval_id,
            proof_kind=proof_kind,
            execution_deadline_at=execution_deadline_at,
        )
    if proof_kind != "RepoRepairProposal":
        raise DurableJobError("repository_execution_proof_kind_invalid")
    proposal, resolved_authority, resolved_approval = await _resolve_repo_repair_proposal(
        current=current,
        claimed=claimed,
        approval_id=approval_id,
    )
    if execution_deadline_at:
        resolved_authority["execution_deadline_at"] = str(execution_deadline_at)
    result = await _execute_repo_change_claimed(
        current=dict(current),
        authority=resolved_authority,
        claimed=dict(claimed),
        approval_id=str(getattr(resolved_approval, "id", "") or proposal.approval_id or approval_id or ""),
        proof_kind=proof_kind,
        execution_deadline_at=execution_deadline_at,
    )
    if resolved_authority.get("sandbox_profile") == "repo-node24-npm-v1":
        # Capacity proof comes from an independently fetched canonical row,
        # never from the adapter result or a client-supplied projection.
        canonical = await _wf.durable_job_repository.get_job(str(current.get("job_id") or ""))
        original = claimed.get("declared_authority") or {}
        original_attempt = original.get("attempt_id") or original.get("work_board_attempt_id")
        canonical_authority = (canonical or {}).get("declared_authority") or {}
        canonical_attempt = canonical_authority.get("attempt_id") or canonical_authority.get("work_board_attempt_id")
        if (
            canonical is not None
            and canonical.get("job_id") == current.get("job_id") == result.get("job_id")
            and canonical.get("status") == result.get("status")
            and canonical.get("authority_digest") == claimed.get("authority_digest")
            and bool(claimed.get("authority_digest"))
            and bool(original_attempt) and canonical_attempt == original_attempt
            and (canonical.get("lease") or {}).get("fencing_token") == (claimed.get("lease") or {}).get("fencing_token")
        ):
            result = {**result, "job": canonical}
    if str(result.get("status") or "") in {"succeeded", "failed"}:
        async with get_session() as db:
            persisted = await db.get(RepoRepairProposalRow, proposal.proposal_id)
            if persisted is not None and persisted.status == "approved":
                persisted.status = "consumed" if str(result.get("status")) == "succeeded" else "execution_failed"
                persisted.last_receipt_id = str(result.get("job_id") or current.get("job_id") or "")
                persisted.revision = int(persisted.revision) + 1
                await db.flush()
    return result



async def _recover_repo_change_preview_job(*, job: dict[str, Any], operator: Any) -> dict[str, Any]:
    """Finish an interrupted admission without re-probing Docker or the repo."""
    from src.api import workflows as _wf

    current = await _wf.durable_job_repository.get_job(str(job.get("job_id") or "")) or job
    status = str(current.get("status") or "")
    if status == "accepted":
        current = await _wf.durable_job_repository.queue_job(
            str(current["job_id"]),
            expected_revision=current.get("revision"),
            expected_fencing_token=int(current.get("fencing_token") or 0),
        )
        status = str(current.get("status") or "")
    if status == "queued":
        current = await _wf.durable_job_repository.claim_job(
            str(current["job_id"]),
            owner=_REPO_CHANGE_SERVICE_LEASE,
            expected_revision=current.get("revision"),
            expected_fencing_token=(current.get("lease") or {}).get("fencing_token"),
            lease_seconds=360,
        )
        status = str(current.get("status") or "")
    if status != "running":
        return {"status": status, "job": current, "deduped": True, "operator_visible": True}
    authority = _raw if isinstance(_raw := current.get("declared_authority"), dict) else {}
    principal_id = str(operator.principal.principal_id)
    session_id = str(operator.session_id)
    lease = _raw if isinstance(_raw := current.get("lease"), dict) else {}
    fingerprint = fingerprint_tool_call(
        _REPO_CHANGE_JOB_KIND,
        {
            "job_id": current.get("job_id"),
            "patch_sha256": authority.get("patch_sha256"),
            "candidate_id": authority.get("candidate_id"),
            "source_packet_id": authority.get("source_packet_id"),
        },
    )
    approval = await _wf.approval_repository.get_or_create_pending(
        session_id=session_id,
        tool_name=_REPO_CHANGE_JOB_KIND,
        risk_level="high",
        summary=f"Approve bounded repository change for goal {current.get('goal_id')}",
        fingerprint=fingerprint,
        details={
            "approval_owner_principal_id": principal_id,
            "approval_owner_operator_session_id": session_id,
            "approval_operator_principal_id": principal_id,
            "approval_execution_owner_principal_id": principal_id,
            "approval_execution_session_id": session_id,
            "approval_conversation_id": session_id,
            "durable_job_id": current.get("job_id"),
            "durable_owner_kind": "user",
            "durable_owner_principal_id": principal_id,
            "durable_authority_digest": current.get("authority_digest"),
            "durable_goal_id": current.get("goal_id"),
            "durable_goal_revision": current.get("goal_revision"),
            "durable_capability_version": _REPO_CHANGE_CAPABILITY_VERSION,
            "durable_budget_digest": current.get("budget_digest"),
            "patch_sha256": authority.get("patch_sha256"),
            "base_digest": authority.get("base_digest"),
            "candidate_id": authority.get("candidate_id"),
            "evidence_refs": authority.get("evidence_refs") or [],
            "source_packet_id": authority.get("source_packet_id"),
            "dossier_artifact_id": authority.get("dossier_artifact_id"),
            "dossier_sha256": authority.get("dossier_sha256"),
            "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=_REPO_CHANGE_APPROVAL_TTL_SECONDS)).timestamp(),
        },
    )
    bound = await _wf.durable_job_repository.bind_approval_id(
        str(current["job_id"]),
        approval.id,
        owner=str(lease.get("owner") or _REPO_CHANGE_SERVICE_LEASE),
        fencing_token=int(lease.get("fencing_token") or 0),
        expected_revision=current.get("revision"),
    )
    await _wf.approval_repository.update_pending_details(
        approval.id,
        owner_principal_id=principal_id,
        operator_session_id=session_id,
        updates={
            "approval_id": approval.id,
            "durable_approval_id": approval.id,
            "authority_digest": bound.get("authority_digest"),
            "durable_authority_digest": bound.get("authority_digest"),
            "approval_expires_at": approval.expires_at.timestamp() if approval.expires_at else None,
        },
    )
    held = await _wf.durable_job_repository.transition_job(
        str(current["job_id"]),
        "awaiting_approval",
        owner=str(lease.get("owner") or _REPO_CHANGE_SERVICE_LEASE),
        fencing_token=int(lease.get("fencing_token") or 0),
        expected_revision=bound.get("revision"),
        reason="repo_change_approval_required_recovered",
    )
    return {
        "status": "awaiting_approval",
        "approval_id": approval.id,
        "base_digest": authority.get("base_digest"),
        "patch_sha256": authority.get("patch_sha256"),
        "profile": authority.get("profile"),
        "image_digest": authority.get("image_digest"),
        "allowed_paths": authority.get("allowed_paths") or [],
        "test_args": authority.get("test_args") or [],
        **held,
    }



async def _preview_repo_change_for_operator(
    req: RepoChangePreviewRequest,
    operator: AuthenticatedOperator,
    *,
    work_board_task_id: str | None = None,
    work_board_attempt_id: str | None = None,
    work_board_parent_handoff_context: list[dict[str, Any]] | None = None,
    work_board_parent_handoff_digest: str | None = None,
):
    from src.api import workflows as _wf
    if (work_board_task_id is None) != (work_board_attempt_id is None):
        raise HTTPException(status_code=409, detail={"code": "work_board_binding_invalid"})
    parent_handoff_context = list(work_board_parent_handoff_context or [])
    parent_handoff_digest = str(work_board_parent_handoff_digest or "")
    if parent_handoff_context:
        encoded_handoffs = json.dumps(
            parent_handoff_context,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
        if (
            not work_board_task_id
            or len(encoded_handoffs.encode("utf-8")) > 32_768
            or hashlib.sha256(encoded_handoffs.encode("utf-8")).hexdigest() != parent_handoff_digest
            or any(
                not isinstance(item, dict)
                or item.get("status") != "verified"
                or item.get("child_task_id") != work_board_task_id
                for item in parent_handoff_context
            )
        ):
            raise HTTPException(status_code=409, detail={"code": "work_board_handoff_binding_invalid"})
    elif parent_handoff_digest:
        raise HTTPException(status_code=409, detail={"code": "work_board_handoff_binding_invalid"})
    principal_id = str(operator.principal.principal_id)
    idempotency_scope = "work-board-attempt" if work_board_task_id else "repo-change"
    idempotency_key = (
        f"{work_board_task_id}:{work_board_attempt_id}"
        if work_board_task_id
        else req.idempotency_key
    )
    job_id = _repo_change_job_id(principal_id, idempotency_key)
    existing = await _wf.durable_job_repository.get_job(job_id)
    if existing is not None:
        owner = _raw if isinstance(_raw := existing.get("owner"), dict) else {}
        authority = _raw if isinstance(_raw := existing.get("declared_authority"), dict) else {}
        if str(owner.get("principal_id") or "") != principal_id:
            raise HTTPException(status_code=403, detail={"code": "repo_change_owner_mismatch"})
        if str(authority.get("session_id") or "") != str(operator.session_id):
            raise HTTPException(status_code=403, detail={"code": "repo_change_session_mismatch"})
        immutable_conflicts = []
        for field, requested, stored in (
            ("patch_sha256", req.patch_sha256, authority.get("patch_sha256")),
            ("candidate_id", req.candidate_id, authority.get("candidate_id")),
            ("goal_id", req.goal_id, existing.get("goal_id")),
            ("goal_revision", req.goal_revision, existing.get("goal_revision")),
            ("patch_artifact_id", req.patch_artifact_id, authority.get("patch_artifact_id")),
        ):
            if stored is not None and str(requested) != str(stored):
                immutable_conflicts.append(field)
        if immutable_conflicts:
            raise HTTPException(
                status_code=409,
                detail={"code": "repo_change_idempotency_conflict", "fields": immutable_conflicts},
            )
        if authority.get("parent_handoff_digest") != (parent_handoff_digest or None):
            raise HTTPException(
                status_code=409,
                detail={"code": "repo_change_idempotency_conflict", "fields": ["parent_handoff_digest"]},
            )
        # The idempotency row is authoritative.  Compare every execution
        # input before the recovery/preflight branch so a repeated key cannot
        # silently adopt a different repository, sandbox policy, or priority.
        requested_repository_ref = _repo_change_repository_ref_for_compare(req.repository_path)
        requested_allowed_paths = tuple(
            _repo_change_safe_relative(value, field_name="allowed_path")
            for value in req.allowed_paths
        )
        if len(set(requested_allowed_paths)) != len(requested_allowed_paths):
            raise HTTPException(status_code=422, detail={"code": "allowed_paths_duplicate"})
        requested_test_args = _validate_repo_test_args(
            tuple(str(value).strip() for value in req.test_args),
            requested_allowed_paths,
        )
        checks: tuple[tuple[str, Any, Any], ...] = (
            ("repository_path", requested_repository_ref, authority.get("repository_ref")),
            ("allowed_paths", list(requested_allowed_paths), authority.get("allowed_paths")),
            ("test_args", list(requested_test_args), authority.get("test_args")),
            ("priority", req.priority, existing.get("priority")),
            ("deadline_seconds", req.deadline_seconds, authority.get("deadline_seconds")),
            ("parent_handoff_digest", parent_handoff_digest or None, authority.get("parent_handoff_digest")),
        )
        for field, requested, stored in checks:
            if stored is not None and requested != stored:
                immutable_conflicts.append(field)
        if immutable_conflicts:
            raise HTTPException(
                status_code=409,
                detail={"code": "repo_change_idempotency_conflict", "fields": immutable_conflicts},
            )
        status = str(existing.get("status") or "")
        if status in {"accepted", "queued"}:
            try:
                return await _recover_repo_change_preview_job(job=existing, operator=operator)
            except (DurableJobError, RepoSandboxError, ValueError) as exc:
                raise HTTPException(status_code=409, detail={"code": "repo_change_recovery_blocked", "reason": str(exc)}) from exc
        if status in {
            "running",
            "awaiting_approval",
            "blocked",
            "failed",
            "succeeded",
            "degraded",
            "cancelled",
            "unknown_external_effect",
            "cost_liability",
        }:
            return {"status": status, "job": existing, "deduped": True, "operator_visible": True}
    sandbox = _wf.RootlessDockerRepoSandbox()
    preflight = sandbox.preflight()
    if not preflight.ok:
        return {"status": "blocked", "reason_code": preflight.reason, "preflight": preflight.as_receipt(), "operator_visible": True}
    if not _WORKFLOW_SAFE_ARTIFACT_DIGEST_RE.fullmatch(req.patch_sha256):
        raise HTTPException(status_code=422, detail={"code": "patch_sha256_invalid"})
    allowed_paths = tuple(_repo_change_safe_relative(value, field_name="allowed_path") for value in req.allowed_paths)
    if len(set(allowed_paths)) != len(allowed_paths):
        raise HTTPException(status_code=422, detail={"code": "allowed_paths_duplicate"})
    test_args = _validate_repo_test_args(
        tuple(str(value).strip() for value in req.test_args),
        allowed_paths,
    )
    candidate_proof = await _wf._resolve_repo_change_candidate(
        candidate_id=req.candidate_id,
        goal_id=req.goal_id,
        goal_revision=req.goal_revision,
        owner_principal_id=principal_id,
        owner_session_id=str(operator.session_id),
        evidence_refs=req.evidence_refs,
    )
    patch = _wf._repo_change_read_patch(req.patch_artifact_id)
    if hashlib.sha256(patch).hexdigest() != req.patch_sha256:
        raise HTTPException(status_code=409, detail={"code": "patch_digest_changed"})
    repository = sandbox.validate_snapshot_root(req.repository_path)
    workspace = _repo_change_workspace_root()
    repository_ref = repository.relative_to(workspace).as_posix()
    with tempfile.TemporaryDirectory(prefix="seraph-repo-preview-") as temp_dir:
        snapshot = sandbox.snapshot_repository(repository, Path(temp_dir) / "snapshot")
    image = sandbox.validate_image_digest(sandbox.config.worker_image_digest)
    authority = {
        "principal": principal_id, "owner_kind": "user", "session_id": str(operator.session_id),
        "capability_version": _REPO_CHANGE_CAPABILITY_VERSION, "profile": str(sandbox.config.profile),
        "image_digest": image, "base_digest": snapshot.digest, "patch_artifact_id": req.patch_artifact_id,
        "patch_sha256": req.patch_sha256, "repository_ref": repository_ref, "allowed_paths": list(allowed_paths),
        "test_args": list(test_args), "deadline_seconds": int(req.deadline_seconds), "budget_microusd": 0,
        "limits_digest": limits_digest(sandbox.limits),
        "candidate_id": req.candidate_id, "evidence_refs": candidate_proof["evidence_refs"],
        "source_watch_id": candidate_proof["source_watch_id"],
        "source_watch_job_id": candidate_proof["source_watch_job_id"],
        "source_packet_id": candidate_proof["source_packet_id"],
        "source_plan_revision": candidate_proof["source_plan_revision"],
        "dossier_artifact_id": candidate_proof["dossier_artifact_id"],
        "dossier_sha256": candidate_proof["dossier_sha256"],
    }
    if parent_handoff_context:
        authority["parent_handoff_digest"] = parent_handoff_digest
    spec = DurableJobSpec(
        identity=DurableJobIdentity(
            job_id=job_id, owner_kind="user", owner_principal_id=principal_id, job_kind=_REPO_CHANGE_JOB_KIND,
            capability_version=_REPO_CHANGE_CAPABILITY_VERSION, idempotency_scope=idempotency_scope, idempotency_key=idempotency_key,
        ),
        inputs={"base_digest": snapshot.digest, "patch_sha256": req.patch_sha256, "candidate_id": req.candidate_id, "repository_ref": repository_ref, "allowed_paths": list(allowed_paths), "test_args": list(test_args), **candidate_proof, **({"parent_handoff_context": parent_handoff_context, "parent_handoff_digest": parent_handoff_digest} if parent_handoff_context else {})},
        session_id=str(operator.session_id), operator_session_id=str(operator.session_id), goal_id=req.goal_id,
        goal_revision=req.goal_revision, candidate_id=req.candidate_id, priority=req.priority, declared_authority=authority,
        deadline_at=datetime.now(timezone.utc) + timedelta(seconds=_REPO_CHANGE_JOB_TTL_SECONDS), max_attempts=1,
        run_fingerprint=hashlib.sha256(json.dumps(authority, sort_keys=True).encode("utf-8")).hexdigest(), budget_microusd=0,
    )
    try:
        admitted = await _wf.durable_job_repository.admit_job(spec)
        admission_receipt = admitted.get("receipt") if isinstance(admitted, dict) else None
        admission_is_deduped = (
            isinstance(admission_receipt, dict)
            and admission_receipt.get("status") == "deduped"
        )
        existing_status = str(admitted.get("status") or "")
        if admission_is_deduped and existing_status not in {"accepted", "queued"}:
            # The durable admission row is authoritative for repeated or
            # terminal invocations.  Do not create a fresh approval for a
            # running, awaiting, failed, blocked, or terminal job.
            return admitted
        if existing_status == "accepted":
            admitted = await _wf.durable_job_repository.queue_job(
                job_id,
                expected_revision=admitted.get("revision"),
                expected_fencing_token=int(admitted.get("fencing_token") or 0),
            )
            existing_status = str(admitted.get("status") or "")
        if existing_status == "queued":
            queued = admitted
            claimed = await _wf.durable_job_repository.claim_job(
                job_id,
                owner=_REPO_CHANGE_SERVICE_LEASE,
                expected_revision=queued.get("revision"),
                expected_fencing_token=(queued.get("lease") or {}).get("fencing_token"),
                lease_seconds=360,
            )
        elif existing_status == "accepted":
            raise DurableJobTransitionError("repo-change admission could not be queued")
        else:
            queued = await _wf.durable_job_repository.queue_job(job_id, expected_revision=admitted.get("revision"))
            claimed = await _wf.durable_job_repository.claim_job(
                job_id, owner=_REPO_CHANGE_SERVICE_LEASE, expected_revision=queued.get("revision"),
                expected_fencing_token=(queued.get("lease") or {}).get("fencing_token"), lease_seconds=360,
            )
        if claimed.get("status") == "awaiting_approval":
            return {"status": "awaiting_approval", **claimed}
        lease = claimed.get("lease") or {}
        fingerprint = fingerprint_tool_call(
            _REPO_CHANGE_JOB_KIND,
            {"job_id": job_id, "base_digest": snapshot.digest, "patch_sha256": req.patch_sha256, "candidate_id": req.candidate_id, "source_packet_id": candidate_proof["source_packet_id"]},
        )
        approval = await _wf.approval_repository.get_or_create_pending(
            session_id=str(operator.session_id), tool_name=_REPO_CHANGE_JOB_KIND, risk_level="high",
            summary=f"Approve bounded repository change for goal {req.goal_id}", fingerprint=fingerprint,
            details={
                "approval_owner_principal_id": principal_id, "approval_owner_operator_session_id": str(operator.session_id),
                "approval_operator_principal_id": principal_id, "approval_execution_owner_principal_id": principal_id,
                "approval_execution_session_id": str(operator.session_id), "approval_conversation_id": str(operator.session_id),
                "durable_job_id": job_id, "durable_owner_kind": "user", "durable_owner_principal_id": principal_id,
                "durable_authority_digest": claimed.get("authority_digest"), "durable_goal_id": req.goal_id,
                "durable_goal_revision": req.goal_revision, "durable_capability_version": _REPO_CHANGE_CAPABILITY_VERSION,
                "durable_budget_digest": claimed.get("budget_digest"), "patch_sha256": req.patch_sha256,
                "base_digest": snapshot.digest, "candidate_id": req.candidate_id,
                "evidence_refs": candidate_proof["evidence_refs"],
                "source_packet_id": candidate_proof["source_packet_id"],
                "dossier_artifact_id": candidate_proof["dossier_artifact_id"],
                "dossier_sha256": candidate_proof["dossier_sha256"],
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=_REPO_CHANGE_APPROVAL_TTL_SECONDS)).timestamp(),
            },
        )
        bound = await _wf.durable_job_repository.bind_approval_id(
            job_id, approval.id, owner=str(lease.get("owner") or _REPO_CHANGE_SERVICE_LEASE),
            fencing_token=int(lease.get("fencing_token") or 0), expected_revision=claimed.get("revision"),
        )
        await _wf.approval_repository.update_pending_details(
            approval.id, owner_principal_id=principal_id, operator_session_id=str(operator.session_id),
            updates={"approval_id": approval.id, "durable_approval_id": approval.id, "authority_digest": bound.get("authority_digest"), "durable_authority_digest": bound.get("authority_digest"), "approval_expires_at": approval.expires_at.timestamp() if approval.expires_at else None},
        )
        held = await _wf.durable_job_repository.transition_job(
            job_id, "awaiting_approval", owner=str(lease.get("owner") or _REPO_CHANGE_SERVICE_LEASE),
            fencing_token=int(lease.get("fencing_token") or 0), expected_revision=bound.get("revision"), reason="repo_change_approval_required",
        )
        return {"status": "awaiting_approval", "approval_id": approval.id, "base_digest": snapshot.digest, "patch_sha256": req.patch_sha256, "profile": str(sandbox.config.profile), "image_digest": image, "allowed_paths": list(allowed_paths), "test_args": list(test_args), "limits": {field: getattr(sandbox.limits, field) for field in sandbox.limits.__dataclass_fields__}, **held}
    except (DurableJobError, RepoSandboxError, ValueError) as exc:
        raise HTTPException(status_code=409, detail={"code": "repo_change_admission_blocked", "reason": str(exc)}) from exc



async def cancel_repo_change_for_authenticated_operator(
    job_id: str,
    *,
    operator: AuthenticatedOperator,
    reason: str,
):
    """Cancel a repo-change job for an already authenticated owner.

    The HTTP route and the work-board adapter share this exact cleanup and
    durable readback path.  The board dispatcher passes the live operator
    resolved from the task owner session; it never constructs a synthetic
    ``Request`` or bypasses the route's owner/session checks.
    """
    from src.api import workflows as _wf

    job = await _wf.durable_job_repository.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "repo_change_job_not_found"})
    if str(job.get("owner", {}).get("principal_id") or "") != str(operator.principal.principal_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_owner_mismatch"})
    if str((job.get("declared_authority") or {}).get("session_id") or "") != str(operator.session_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_session_mismatch"})
    status = str(job.get("status") or "")
    if status in {"queued", "awaiting_approval", "accepted", "paused", "blocked"}:
        if status == "blocked" and _repo_change_dispatch_reserved(job):
            try:
                authority = await _repo_change_recovery_authority(job)
            except (OSError, RepoSandboxError, ValueError):
                authority = {}
            dispatch_ok, dispatch_reason, dispatch_payload = _repo_change_dispatch_contract(job, authority)
            if not dispatch_ok or dispatch_payload is None:
                uncertain = await _wf.durable_job_repository.transition_job(
                    job_id,
                    "unknown_external_effect",
                    expected_revision=job.get("revision"),
                    reason=dispatch_reason or "recovery_dispatch_contract_mismatch",
                    result={
                        "learning": "no_learning",
                        "memory_status": "no_learning",
                        "dispatch_contract": "mismatch",
                        "operator_action": "reconcile_or_cancel",
                    },
                )
                return {
                    "status": uncertain.get("status"),
                    "job": uncertain,
                    "operator_action": "reconcile_or_cancel",
                }
            try:
                reserved = await _repo_change_reserve_cancel_cleanup(job, reason=reason)
            except (DurableJobError, DurableJobTransitionError, ValueError) as exc:
                latest = await _wf.durable_job_repository.get_job(job_id)
                if latest is not None and str(latest.get("status") or "") in {
                    "cancelled",
                    "unknown_external_effect",
                    "succeeded",
                    "failed",
                    "blocked",
                }:
                    latest_status = str(latest.get("status"))
                    return {
                        "status": latest_status,
                        "job": latest,
                        "operator_action": _repo_change_terminal_action(latest_status),
                    }
                raise HTTPException(
                    status_code=409,
                    detail={"code": "repo_change_cancel_race", "reason": str(exc), "operator_visible": True},
                ) from exc
            # Keep the canonical proposal/source-bound fields recovered above;
            # the checkpoint contributes only the accepted attempt/fence.
            authority = _repo_change_execution_authority(
                {"declared_authority": authority},
                dispatch_payload,
            )
            executor_kind = str(authority.get("executor_kind") or "docker_rootless")
            try:
                executor = _build_repo_repair_executor_for_authority(authority)
                await asyncio.to_thread(
                    _preflight_approved_executor_for_cleanup,
                    executor,
                    authority,
                )
                if executor_kind == "local":
                    cleanup = await asyncio.to_thread(
                        executor.cancel,
                        job_id=job_id,
                        authority=authority,
                    )
                else:
                    token = _wf.RootlessDockerRepoSandbox._server_token(job_id)
                    cleanup = await asyncio.to_thread(
                        executor.cancel,
                        container_name=str(dispatch_payload["container_name"]),
                        additional_container_names=(f"{token}-loader",),
                        input_volume=str(dispatch_payload["input_volume"]),
                    )
            except (OSError, RepoSandboxError, ValueError) as exc:
                cleanup = {"status": "unknown_external_effect", "reason": "cleanup_unproven", "error": type(exc).__name__}
            return await _repo_change_settle_reserved_cancel(reserved, cleanup=cleanup, reason=reason)
        cancelled = await _wf.durable_job_repository.transition_job(
            job_id,
            "cancelled",
            reason=reason,
            expected_revision=job.get("revision"),
            result={"learning": "no_learning", "memory_status": "no_learning"},
        )
        return {"status": cancelled.get("status"), "job": cancelled}
    if status == "running":
        token = _wf.RootlessDockerRepoSandbox._server_token(job_id)
        lease = job.get("lease") or {}
        original_cancel_owner = str(lease.get("owner") or "")
        try:
            original_cancel_fence = int(lease.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "repo_change_cancel_lease_invalid", "operator_visible": True},
            ) from exc
        if not original_cancel_owner or original_cancel_fence <= 0:
            raise HTTPException(
                status_code=409,
                detail={"code": "repo_change_cancel_lease_invalid", "operator_visible": True},
            )
        try:
            checkpoint = await _wf.durable_job_repository.record_checkpoint(
                job_id,
                checkpoint_id="cancel_requested",
                    state={"phase": "cancel_requested", "reason": reason},
                owner=str(lease.get("owner") or ""),
                fencing_token=int(lease.get("fencing_token") or 0),
                expected_revision=job.get("revision"),
            )
        except (DurableJobError, ValueError) as exc:
            latest = await _wf.durable_job_repository.get_job(job_id)
            if latest is not None and str(latest.get("status") or "") in {
                "cancelled",
                "unknown_external_effect",
                "succeeded",
                "failed",
                "blocked",
            }:
                latest_status = str(latest.get("status"))
                return {
                    "status": latest_status,
                    "job": latest,
                    "operator_action": (
                        "reconcile_or_cancel"
                        if latest_status == "unknown_external_effect"
                        else "retry_or_cancel"
                        if latest_status in {"failed", "blocked"}
                        else "none"
                    ),
                }
            raise HTTPException(
                status_code=409,
                detail={"code": "repo_change_cancel_race", "reason": str(exc), "operator_visible": True},
            ) from exc

        latest = await _wf.durable_job_repository.get_job(job_id) or checkpoint
        latest_status = str(latest.get("status") or "")
        if latest_status in {"cancelled", "unknown_external_effect", "succeeded", "failed", "blocked"}:
            return {
                "status": latest_status,
                "job": latest,
                "operator_action": (
                    "reconcile_or_cancel"
                    if latest_status == "unknown_external_effect"
                    else "retry_or_cancel"
                    if latest_status in {"failed", "blocked"}
                    else "none"
                ),
            }
        checkpoint_lease = latest.get("lease") or checkpoint.get("lease") or lease
        try:
            checkpoint_owner = str(checkpoint_lease.get("owner") or "")
            checkpoint_fence = int(checkpoint_lease.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise HTTPException(
                status_code=409,
                detail={"code": "repo_change_cancel_lease_invalid", "operator_visible": True},
            ) from exc
        if checkpoint_owner != original_cancel_owner or checkpoint_fence != original_cancel_fence:
            return {
                "status": "unknown_external_effect",
                "durable_status": latest_status,
                "reason_code": "repository_cancel_lease_changed",
                "operator_action": "reconcile_or_cancel",
                "job": latest,
                "operator_visible": True,
            }
        dispatch_reserved = _repo_change_dispatch_reserved(latest) or _repo_change_dispatch_reserved(checkpoint)
        dispatch_payload = None
        if dispatch_reserved:
            try:
                authority = await _repo_change_recovery_authority(
                    latest,
                    _repo_change_dispatch_checkpoint(latest) or _repo_change_dispatch_checkpoint(checkpoint),
                )
            except (OSError, RepoSandboxError, ValueError):
                authority = {}
            dispatch_ok, dispatch_reason, dispatch_payload = _repo_change_dispatch_contract(latest, authority)
            if not dispatch_ok or dispatch_payload is None:
                uncertain = await _wf.durable_job_repository.transition_job(
                    job_id,
                    "unknown_external_effect",
                    owner=str(checkpoint_lease.get("owner") or "") or None,
                    fencing_token=int(checkpoint_lease.get("fencing_token") or 0) or None,
                    expected_revision=latest.get("revision"),
                    reason=dispatch_reason or "recovery_dispatch_contract_mismatch",
                    result={
                        "learning": "no_learning",
                        "memory_status": "no_learning",
                        "dispatch_contract": "mismatch",
                        "operator_action": "reconcile_or_cancel",
                    },
                )
                return {
                    "status": uncertain.get("status"),
                    "reason_code": dispatch_reason or "recovery_dispatch_contract_mismatch",
                    "operator_action": "reconcile_or_cancel",
                    "job": uncertain,
                }
        try:
            reserved = await _repo_change_reserve_cancel_cleanup(
                latest,
                reason=reason,
                expected_owner=original_cancel_owner,
                expected_fencing_token=original_cancel_fence,
            )
        except (DurableJobError, DurableJobTransitionError, ValueError) as exc:
            latest_after_race = await _wf.durable_job_repository.get_job(job_id)
            if latest_after_race is not None and str(latest_after_race.get("status") or "") in {
                "cancelled",
                "unknown_external_effect",
                "succeeded",
                "failed",
                "blocked",
            }:
                latest_status = str(latest_after_race.get("status"))
                return {
                    "status": latest_status,
                    "job": latest_after_race,
                    "operator_action": _repo_change_terminal_action(latest_status),
                }
            raise HTTPException(
                status_code=409,
                detail={"code": "repo_change_cancel_race", "reason": str(exc), "operator_visible": True},
            ) from exc
        execution_authority = authority if dispatch_reserved else _repo_change_execution_authority(latest, dispatch_payload)
        execution_kind = str(execution_authority.get("executor_kind") or "docker_rootless")
        try:
            executor = _build_repo_repair_executor_for_authority(execution_authority)
            await asyncio.to_thread(
                _preflight_approved_executor_for_cleanup,
                executor,
                execution_authority,
            )
            if execution_kind == "local":
                cleanup = await asyncio.to_thread(
                    executor.cancel,
                    job_id=job_id,
                    authority=execution_authority,
                )
            else:
                worker_name = str((dispatch_payload or {}).get("container_name") or f"{token}-worker")
                input_volume = str((dispatch_payload or {}).get("input_volume") or f"{token}-input")
                cleanup = await asyncio.to_thread(
                    executor.cancel,
                    container_name=worker_name,
                    additional_container_names=(f"{token}-loader",),
                    input_volume=input_volume,
                )
        except (OSError, RepoSandboxError, ValueError) as exc:
            latest_after_error = await _wf.durable_job_repository.get_job(job_id) or latest
            if str(latest_after_error.get("status") or "") in {
                "cancelled",
                "succeeded",
                "failed",
                "blocked",
            }:
                latest_status = str(latest_after_error.get("status"))
                return {
                    "status": latest_status,
                    "reason_code": "cancel_race",
                    "job": latest_after_error,
                    "operator_action": "reconcile_or_cancel" if latest_status == "unknown_external_effect" else "none",
                }
            cleanup = {
                "status": "unknown_external_effect",
                "reason": "cancel_unavailable",
                "error": type(exc).__name__,
            }
            return await _repo_change_settle_reserved_cancel(
                reserved,
                cleanup=cleanup,
                reason="cancel_unavailable",
            )
        latest_after_cleanup = await _wf.durable_job_repository.get_job(job_id) or latest
        latest_status = str(latest_after_cleanup.get("status") or "")
        if latest_status in {"cancelled", "unknown_external_effect", "succeeded", "failed", "blocked"}:
            if latest_status == "unknown_external_effect":
                return await _repo_change_settle_reserved_cancel(reserved, cleanup=cleanup, reason=reason)
            return {
                "status": latest_status,
                "cleanup": cleanup,
                "job": latest_after_cleanup,
                "operator_action": (
                    "reconcile_or_cancel"
                    if latest_status == "unknown_external_effect"
                    else "retry_or_cancel"
                    if latest_status in {"failed", "blocked"}
                    else "none"
                ),
            }
        return await _repo_change_settle_reserved_cancel(reserved, cleanup=cleanup, reason=reason)
    return {"status": status, "job": job, "operator_action": "reconcile" if status == "unknown_external_effect" else "none"}



async def _repo_change_reconcile_node_process_cleanup(job: dict[str, Any], operator: Any) -> dict[str, Any] | None:
    """Consume original cancelled ECHILD proof without adopting task output."""
    from src.api import workflows as _wf
    declared = job.get("declared_authority") or {}
    if job.get("job_kind") != "engineering.repo-repair.v1" or declared.get("sandbox_profile") != "repo-node24-npm-v1":
        return None
    from src.workflows.job_runtime import NodeProcessCleanupSettlement
    from src.workflows.repair_capacity import clear_exact_repo_repair_quarantine
    try:
        authority = await _repo_change_recovery_authority(job)
        dispatch_ok, _, dispatch = _repo_change_dispatch_contract(job, authority)
        if not dispatch_ok or dispatch is None:
            return None
        settled = await _wf.durable_job_repository.settle_node_process_cleanup(NodeProcessCleanupSettlement(
            job_id=str(job["job_id"]), expected_revision=int(job["revision"]),
            owner_principal_id=str(operator.principal.principal_id), owner_session_id=str(operator.session_id),
            authority=authority, dispatch=dispatch,
        ))
        # The repository transaction committed before physical quarantine clear.
        clear_exact_repo_repair_quarantine(settings.workspace_dir, job_id=str(job["job_id"]),
            attempt_id=str(dispatch["attempt_id"]), fencing_token=int(dispatch["fencing_token"]),
            authority_digest=str(job["authority_digest"]))
        return {"status":"unknown_external_effect", "durable_status":"unknown_external_effect", "job":settled,
                "recovery":"physical_process_cleanup_reconciled", "readback_scope":"process_cleanup_only",
                "cleanup_receipt_verified":True, "physical_capacity_released":True,
                "operator_action":"reconcile_task_and_cost_liability", "learning":"no_learning", "operator_visible":True}
    except (DurableJobError, RepoSandboxError, OSError, ValueError, TypeError):
        return None



async def _recover_repo_change_after_restart_inner(
    *,
    job: dict[str, Any],
    operator: Any,
    cancellation_claim: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Adopt a matching worker without replaying the approved operation."""
    from src.api import workflows as _wf

    job_id = str(job["job_id"])
    authority = _raw if isinstance(_raw := job.get("declared_authority"), dict) else {}
    status = str(job.get("status") or "")
    local_finalized = await _repo_change_reconcile_verified_local_result(
        job=job,
        authority=authority,
    )
    if local_finalized is not None:
        return local_finalized
    if status == "unknown_external_effect":
        process_cleanup = await _repo_change_reconcile_node_process_cleanup(job, operator)
        if process_cleanup is not None:
            return process_cleanup
        return {
            "status": "blocked",
            "durable_status": status,
            "reason_code": "reconciliation_required",
            "operator_action": "reconcile_or_cancel_before_retry",
            "side_effects": "none",
            "learning": "no_learning",
            "job": job,
        }
    if status != "running":
        return {"status": status, "job": job, "recovery": "terminal_or_not_running", "operator_visible": True}
    lease = _raw if isinstance(_raw := job.get("lease"), dict) else {}
    expires_at = lease.get("expires_at")
    try:
        lease_active = expires_at is not None and datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")) > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        lease_active = False
    if lease_active:
        return {
            "status": "blocked",
            "durable_status": status,
            "reason_code": "recovery_lease_active",
            "operator_action": "wait_for_worker_or_cancel",
            "side_effects": "none",
            "learning": "no_learning",
            "job": job,
        }
    try:
        authority = await _repo_change_recovery_authority(job)
    except (OSError, RepoSandboxError, ValueError):
        authority = {}
    dispatch_ok, dispatch_reason, dispatch_payload = _repo_change_dispatch_contract(job, authority)
    if not dispatch_ok:
        try:
            stale = await _wf.durable_job_repository.recover_stale_job(job_id)
        except (DurableJobError, ValueError) as exc:
            return {
                "status": "blocked",
                "job_id": job_id,
                "reason_code": dispatch_reason,
                "operator_action": "reconcile_or_cancel" if dispatch_reason.endswith("mismatch") else "fresh_preview_required",
                "recovery_error": type(exc).__name__,
                "operator_visible": True,
                "learning": "no_learning",
            }
        return {
            "status": str(stale.get("status") or "blocked"),
            "job_id": job_id,
            "job": stale,
            "reason_code": dispatch_reason,
            "operator_action": "reconcile_or_cancel" if dispatch_reason.endswith("mismatch") else "fresh_preview_required",
            "operator_visible": True,
            "learning": "no_learning",
        }
    try:
        claimed = await _wf.durable_job_repository.transfer_lease(
            job_id,
            # A normal worker already uses ``service:repo-change``.  Recovery
            # must transfer to a distinct owner so the durable CAS can fence
            # the expired worker instead of rejecting an identical-owner
            # transfer.
            to_owner=_REPO_CHANGE_RECOVERY_LEASE,
            from_owner=str(lease.get("owner") or ""),
            expected_revision=job.get("revision"),
            expected_fencing_token=lease.get("fencing_token"),
            lease_seconds=int(authority.get("deadline_seconds", 180)) + 60,
            expected_state="running",
        )
    except (DurableJobError, ValueError) as exc:
        return {
            "status": "blocked",
            "job_id": job_id,
            "reason_code": "restart_lease_recovery_blocked",
            "reason": "lease_transfer_failed",
            "error_type": type(exc).__name__,
            "operator_visible": True,
            "learning": "no_learning",
        }

    lease = _raw if isinstance(_raw := claimed.get("lease"), dict) else {}
    owner = str(lease.get("owner") or _REPO_CHANGE_SERVICE_LEASE)
    fencing_token = int(lease.get("fencing_token") or 0)
    revision = int(claimed.get("revision") or 0)
    claimed_owner = owner
    claimed_fencing_token = fencing_token
    if cancellation_claim is not None:
        cancellation_claim.update(
            {
                "acquired": True,
                "owner": claimed_owner,
                "fencing_token": claimed_fencing_token,
            }
        )

    async def current_recovery_claim() -> dict[str, Any]:
        latest = await _wf.durable_job_repository.get_job(job_id)
        if not latest:
            raise DurableJobError("repository recovery root missing")
        live_lease = _raw if isinstance(_raw := latest.get("lease"), dict) else {}
        try:
            live_fence = int(live_lease.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise DurableJobLeaseError("repository recovery lease is malformed") from exc
        status = str(latest.get("status") or "")
        if status in {"cancelled", "unknown_external_effect", "cost_liability"}:
            return latest
        if status != "running" or str(live_lease.get("owner") or "") != claimed_owner or live_fence != claimed_fencing_token:
            raise DurableJobLeaseError("repository recovery lease changed")
        return latest

    def recovery_claim_matches(latest: Mapping[str, Any] | None) -> bool:
        if not isinstance(latest, Mapping):
            return False
        raw_live_lease = latest.get("lease")
        live_lease = raw_live_lease if isinstance(raw_live_lease, Mapping) else {}
        try:
            live_fence = int(live_lease.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError):
            return False
        return (
            str(latest.get("status") or "") == "running"
            and str(live_lease.get("owner") or "") == claimed_owner
            and live_fence == claimed_fencing_token
        )

    async def record_repo_phase(phase: str, **details: Any) -> dict[str, Any]:
        nonlocal revision
        latest = await current_recovery_claim()
        if str(latest.get("status") or "") in {"cancelled", "unknown_external_effect", "cost_liability"}:
            raise DurableJobLeaseError("repository recovery root is no longer runnable")
        updated = await _wf.durable_job_repository.record_checkpoint(
            job_id,
            checkpoint_id=phase,
            state={"phase": phase, **details},
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            expected_revision=int(latest.get("revision") or revision),
        )
        raw_updated_lease = updated.get("lease")
        updated_lease = raw_updated_lease if isinstance(raw_updated_lease, Mapping) else {}
        if str(updated_lease.get("owner") or "") != claimed_owner or int(updated_lease.get("fencing_token") or 0) != claimed_fencing_token:
            raise DurableJobLeaseError("repository recovery checkpoint changed execution lease")
        revision = int(updated.get("revision") or revision)
        return updated

    sandbox_task: asyncio.Task[Any] | None = None

    try:
        await record_repo_phase("admitted", job_status="accepted")
        await record_repo_phase("approved", recovery=True)
    except asyncio.CancelledError:
        return await _repo_change_settle_cancelled_sandbox(
            job_id=job_id,
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            task=None,
            recovered=True,
        )
    except (DurableJobError, OSError, RepoSandboxError) as exc:
        latest = await _wf.durable_job_repository.get_job(job_id) or claimed
        status = str(latest.get("status") or "")
        if status in {"cancelled", "unknown_external_effect", "cost_liability"}:
            return {"status": status, "job_id": job_id, "job": latest, "learning": "no_learning", "operator_visible": True}
        return {
            "status": "unknown_external_effect",
            "job_id": job_id,
            "job": latest,
            "reason_code": "repository_recovery_lease_changed",
            "operator_action": "reconcile_or_cancel",
            "error_type": type(exc).__name__,
            "learning": "no_learning",
            "operator_visible": True,
        }
    try:
        try:
            patch = _wf._repo_change_read_patch(str(authority.get("patch_artifact_id") or ""))
        except (HTTPException, OSError) as exc:
            return await _repo_change_patch_read_blocked(
                job_id=job_id,
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                revision=revision,
                exc=exc,
                authority=authority,
                recovered=True,
            )
        if hashlib.sha256(patch).hexdigest() != str(authority.get("patch_sha256") or ""):
            return await _repo_change_patch_read_blocked(
                job_id=job_id,
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                revision=revision,
                exc=RepoSandboxError("patch_digest_changed", phase="admitted"),
                authority=authority,
                recovered=True,
            )
        execution_authority = await _repo_change_recovery_authority(claimed, dispatch_payload)
        execution_sandbox = _build_repo_repair_executor_for_authority(execution_authority)
        await asyncio.to_thread(
            _preflight_approved_executor_for_cleanup,
            execution_sandbox,
            execution_authority,
        )
        sandbox_task = _repo_change_track_sandbox_call(
            job_id,
            execution_sandbox.recover_job,
            RepoSandboxJob(
                job_id=job_id,
                repository_root=str(authority.get("repository_ref") or ""),
                patch_bytes=patch,
                allowed_paths=tuple(authority.get("allowed_paths") or ()),
                test_args=tuple(authority.get("test_args") or ()),
                authority_digest=str(job.get("authority_digest") or ""),
                base_digest=str(authority.get("base_digest") or ""),
                deadline_seconds=int(authority.get("deadline_seconds", 180)),
                worker_image_digest=str(authority.get("image_digest") or ""),
                limits_digest=str(authority.get("limits_digest") or ""),
            ),
            expected_container_name=str((dispatch_payload or {}).get("container_name") or ""),
            expected_input_volume=str((dispatch_payload or {}).get("input_volume") or ""),
        )
        try:
            result = await asyncio.shield(sandbox_task)
        except asyncio.CancelledError:
            return await _repo_change_settle_cancelled_sandbox(
                job_id=job_id,
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                task=sandbox_task,
                recovered=True,
            )
    except asyncio.CancelledError:
        return await _repo_change_settle_cancelled_sandbox(
            job_id=job_id,
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            task=sandbox_task,
            recovered=True,
        )
    except (OSError, RepoSandboxError, DurableJobError) as exc:
        latest = await _wf.durable_job_repository.get_job(job_id) or claimed
        status = str(latest.get("status") or "")
        if status in {"cancelled", "unknown_external_effect", "cost_liability"}:
            return {"status": status, "job_id": job_id, "job": latest, "learning": "no_learning", "operator_visible": True}
        if not recovery_claim_matches(latest):
            return {
                "status": "unknown_external_effect",
                "job_id": job_id,
                "job": latest,
                "reason_code": "repository_recovery_lease_changed",
                "operator_action": "reconcile_or_cancel",
                "learning": "no_learning",
                "operator_visible": True,
            }
        failure_status = "failed" if isinstance(exc, RepoSandboxError) and exc.terminal_status == "failed" else "blocked"
        error_code = _repo_change_error_code(exc)
        try:
            await _wf.durable_job_repository.transition_job(
                job_id,
                failure_status,
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                expected_revision=latest.get("revision"),
                reason=error_code,
                result={
                    "learning": "no_learning",
                    "memory_status": "no_learning",
                    "reason_code": error_code,
                    "phase": getattr(exc, "phase", "admitted"),
                    "operator_action": "inspect_output_and_create_fresh_preview" if error_code == "output_lost" else "reconcile_or_cancel",
                },
            )
        except Exception:
            pass
        return {
            "status": failure_status,
            "job_id": job_id,
            "reason_code": error_code,
            "operator_action": "inspect_output_and_create_fresh_preview" if error_code == "output_lost" else "reconcile_or_cancel",
            "learning": "no_learning",
            "operator_visible": True,
        }

    result_phases = result.get("checkpoint_phases") if isinstance(result, dict) else []
    try:
        if isinstance(result_phases, list):
            for phase in ("snapshot_verified", "input_loaded", "tests_finished", "output_exported"):
                if phase in result_phases:
                    await record_repo_phase(phase, recovery=True, profile=authority.get("profile"), image_digest=authority.get("image_digest"))
    except Exception as exc:
        return await _repo_change_local_finalize_pending(
            job_id=job_id,
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            revision=revision,
            recovered=True,
            error_type=type(exc).__name__,
        )
    latest = await _wf.durable_job_repository.get_job(job_id) or claimed
    if str(latest.get("status") or "") in {"cancelled", "unknown_external_effect", "cost_liability"}:
        status = str(latest.get("status"))
        return {"status": status, "job_id": job_id, "job": latest, "learning": "no_learning", "operator_visible": True}
    if not recovery_claim_matches(latest):
        return {
            "status": "unknown_external_effect",
            "job_id": job_id,
            "job": latest,
            "reason_code": "repository_recovery_lease_changed",
            "operator_action": "reconcile_or_cancel",
            "learning": "no_learning",
            "operator_visible": True,
        }
    revision = int(latest.get("revision") or revision)
    if result.get("status") == "unknown_external_effect":
        unknown_result = {
            "learning": "no_learning",
            "memory_status": "no_learning",
            "cleanup": result.get("cleanup"),
            "operator_action": "reconcile_or_cancel",
            "operator_visible": True,
        }
        unknown = await _wf.durable_job_repository.transition_job(
            job_id,
            "unknown_external_effect",
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            expected_revision=revision,
            reason="cleanup_unproven",
            result=unknown_result,
        )
        return {"status": "unknown_external_effect", "job_id": job_id, "job": unknown, **unknown_result}
    if result.get("reason_code") == "output_lost" or result.get("reason") in {"matching_worker_not_found", "output_lost"}:
        output_lost_result = {
            "learning": "no_learning",
            "memory_status": "no_learning",
            "reason_code": "output_lost",
            "phase": "worker_started",
            "operator_action": "inspect_output_and_create_fresh_preview",
            "recovery_action": "create_fresh_preview_and_approval",
            "recovered": True,
            "side_effects": "none",
            "recovery_receipt": {
                "status": "output_lost",
                "dispatch_fence": True,
                "worker_identity": (dispatch_payload or {}).get("container_name"),
                "operator_action": "inspect_output_and_create_fresh_preview",
            },
        }
        failed = await _wf.durable_job_repository.transition_job(
            job_id,
            "failed",
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            expected_revision=revision,
            reason="output_lost",
            result=output_lost_result,
        )
        return {
            "status": "failed",
            "job_id": job_id,
            "job": failed,
            "reason_code": "output_lost",
            "operator_action": "inspect_output_and_create_fresh_preview",
            "recovery_action": "create_fresh_preview_and_approval",
            "recovery_receipt": output_lost_result["recovery_receipt"],
            "learning": "no_learning",
            "operator_visible": True,
        }
    if result.get("status") == "blocked":
        blocked = await _wf.durable_job_repository.transition_job(
            job_id,
            "blocked",
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            expected_revision=revision,
            reason=str(result.get("reason") or "sandbox_recovery_blocked"),
            result={"learning": "no_learning", "memory_status": "no_learning", "preflight": result.get("preflight")},
        )
        return {
            "status": "blocked",
            "job_id": job_id,
            "job": blocked,
            "learning": "no_learning",
            "operator_action": "retry_or_cancel",
            "operator_visible": True,
        }
    outputs = result.get("outputs") if isinstance(result, dict) else {}
    manifest = result.get("manifest") if isinstance(result, dict) else {}
    outputs = _raw if isinstance(_raw := outputs, dict) else {}
    manifest = _raw if isinstance(_raw := manifest, dict) else {}
    try:
        if isinstance(result.get("cleanup"), dict) and result["cleanup"].get("status") == "cleanup_verified":
            cleanup_checkpoint = await record_repo_phase("cleanup_verified", recovery=True)
            revision = int(cleanup_checkpoint.get("revision") or revision)
        written: dict[str, str] = {}
        for name in ("manifest.json", "readback.json", "diff.patch", "pytest.stdout", "pytest.stderr"):
            payload = outputs.get(name)
            if not isinstance(payload, bytes):
                continue
            written[name] = _repo_change_write_artifact(job_id, name, payload)
            receipt = await _wf.durable_job_repository.record_artifact(
                job_id,
                file_path=written[name],
                artifact_type="repo_change_" + name.replace(".", "_"),
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                expected_revision=revision,
            )
            revision = int(receipt.get("revision") or revision)
        readback_path = written.get("readback.json")
        readback_bytes = outputs.get("readback.json")
        if result.get("status") == "succeeded" and readback_path and isinstance(readback_bytes, bytes):
            expected_readback_digest = hashlib.sha256(readback_bytes).hexdigest()
            readback_digest = _wf._repo_change_verify_persisted_artifact(readback_path)
            if readback_digest != expected_readback_digest:
                raise RepoSandboxError("repository result artifact readback digest changed")
            readback_identity_digest = hashlib.sha256(
                f"{job_id}:{readback_path}:{readback_digest}".encode("utf-8")
            ).hexdigest()[:32]
            readback_id = f"repo-change-readback-{readback_identity_digest}"
            receipt = await _wf.durable_job_repository.record_readback(
                job_id,
                target_path=readback_path,
                status="succeeded",
                target_digest=readback_digest,
                content_sha256=readback_digest,
                readback_id=readback_id,
                verified_at=datetime.now(timezone.utc).isoformat(),
                details={"verified": True, "output_exists": True, "workspace_contained": True, "goal_id_read_back": bool(latest.get("goal_id")), "learning": "no_learning", "recovered": True},
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                expected_revision=revision,
            )
            revision = int(receipt.get("revision") or revision)
            checkpoint = await _wf.durable_job_repository.record_checkpoint(
                job_id,
                checkpoint_id="readback_verified",
                state={"phase": "readback_verified", "readback_path": readback_path, "recovered": True},
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                expected_revision=revision,
            )
            revision = int(checkpoint.get("revision") or revision)
            await _record_repo_change_goal_outcome(
                job=latest,
                authority=authority,
                artifact_ref=readback_path,
                recovered=True,
            )
            done = await _wf.durable_job_repository.transition_job(
                job_id,
                "succeeded",
                owner=claimed_owner,
                fencing_token=claimed_fencing_token,
                expected_revision=revision,
                reason="repo_change_restart_readback_verified",
                result={"readback_path": readback_path, "learning": "no_learning", "manifest": manifest, "recovered": True},
                result_summary="Bounded repository change was recovered from the matching worker and read back.",
            )
            return {"status": "succeeded", "job": done, "recovery": "worker_adopted", "learning": "no_learning"}
        failed = await _wf.durable_job_repository.transition_job(
            job_id,
            "failed",
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            expected_revision=revision,
            reason="worker_failed",
            result={"learning": "no_learning", "memory_status": "no_learning", "manifest": manifest, "recovered": True},
        )
        return {"status": "failed", "job": failed, "recovery": "worker_adopted", "learning": "no_learning"}
    except Exception as exc:
        return await _repo_change_local_finalize_pending(
            job_id=job_id,
            owner=claimed_owner,
            fencing_token=claimed_fencing_token,
            revision=revision,
            recovered=True,
            error_type=type(exc).__name__,
        )



async def _recover_repo_change_after_restart(*, job: dict[str, Any], operator: Any) -> dict[str, Any]:
    """Keep restart recovery cancellation visible after worker readback too."""
    from src.api import workflows as _wf

    cancellation_claim: dict[str, Any] = {"acquired": False}
    try:
        return await _wf._recover_repo_change_after_restart_inner(
            job=job,
            operator=operator,
            cancellation_claim=cancellation_claim,
        )
    except asyncio.CancelledError:
        # The inner function records the exact owner/fence immediately after
        # its transfer CAS.  Never infer a claim from the latest row: a
        # successor may use the same recovery owner with a newer fence.
        if not cancellation_claim.get("acquired"):
            latest = None
            try:
                latest = await _wf.durable_job_repository.get_job(str(job.get("job_id") or ""))
            except BaseException:
                latest = None
            return {
                "status": "unknown_external_effect",
                "job_id": str(job.get("job_id") or ""),
                "job": latest if isinstance(latest, Mapping) else job,
                "reason_code": "repository_recovery_cancellation_unclaimed",
                "operator_action": "reconcile_or_cancel",
                "learning": "no_learning",
                "operator_visible": True,
            }
        return await _repo_change_settle_cancelled_sandbox(
            job_id=str(job.get("job_id") or ""),
            owner=str(cancellation_claim.get("owner") or _REPO_CHANGE_RECOVERY_LEASE),
            fencing_token=int(cancellation_claim.get("fencing_token") or 0),
            task=None,
            recovered=True,
        )

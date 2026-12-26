"""Repo-repair ownership, source root, egress facts, and safe projection helpers."""

from collections.abc import Mapping
import json
from typing import Any
from fastapi import HTTPException
from sqlmodel import col, select
from config.settings import settings
from src.auth.service import AuthenticatedOperator
from src.db.engine import get_session
from src.db.models import (
    RepoRepairEgressConsent as RepoRepairEgressConsentRow,
    RepoRepairProposal as RepoRepairProposalRow,
    RepoRepairSourcePacket as RepoRepairSourcePacketRow,
    WorkBoardAttempt,
    WorkBoardTask,
)
from src.execution.repo_sandbox import RepoSandboxError
from src.workflows.job_runtime import DurableJobError
from src.work_board.repository import (
    BoardError,
    WorkBoardOwner,
    WorkBoardRepository,
    _utc_datetime,
)

from src.api.workflows_projections import _safe_board_job_reference
from src.api.workflows_repo_change import (
    _repo_change_dispatch_contract,
    _repo_change_recovery_authority,
)

async def _owned_repo_repair_job(
    job_id: str,
    operator: AuthenticatedOperator,
) -> tuple[str, dict[str, Any]]:
    from src.api import workflows as _wf
    safe_job_id = _safe_board_job_reference(job_id)
    if not safe_job_id:
        raise HTTPException(status_code=404, detail={"code": "repo_repair_job_not_found"})
    job = await _wf.durable_job_repository.get_job(safe_job_id)
    if job is None or str(job.get("job_kind") or "") != "engineering.repo-repair.v1":
        raise HTTPException(status_code=404, detail={"code": "repo_repair_job_not_found"})
    raw_owner = job.get("owner")
    owner = raw_owner if isinstance(raw_owner, Mapping) else {}
    raw_authority = job.get("declared_authority")
    authority = raw_authority if isinstance(raw_authority, Mapping) else {}
    if str(owner.get("principal_id") or "") != str(operator.principal.principal_id):
        raise HTTPException(status_code=403, detail={"code": "repo_repair_owner_mismatch"})
    if str(job.get("session_id") or job.get("operator_session_id") or authority.get("session_id") or "") != str(operator.session_id):
        raise HTTPException(status_code=403, detail={"code": "repo_repair_session_mismatch"})
    return safe_job_id, job



async def _repo_repair_source_root(
    job_id: str,
    operator: AuthenticatedOperator,
) -> bool:
    """Classify only the genuine protected original repository root.

    The source owner distinguishes an absent original checkpoint from a
    corrupted one.  Keep that distinction intact: callers may fall back to
    the legacy path only for a clean ``False`` result, never for an exception.
    """

    from src.api import workflows as _wf
    from src.workflows.repo_repair_source import repository_source_root

    owner = WorkBoardOwner(
        principal_id=str(operator.principal.principal_id),
        session_id=str(operator.session_id),
    )
    async with get_session() as db:
        return bool(await repository_source_root(db, job_id=job_id, owner=owner))



def _repo_repair_source_owner():
    """Use the live Source owner, including its original durable jobs and lane."""
    from src.api.work_board import dispatcher as work_board_dispatcher
    from src.work_board.general_task import GeneralTaskService
    from src.workflows.repo_repair import RepoRepairService

    tasks = work_board_dispatcher.general_tasks
    source = getattr(tasks, "repository_source_service", None)
    if (type(tasks) is not GeneralTaskService or not tasks.started
            or type(source) is not RepoRepairService or source.jobs is None):
        raise HTTPException(status_code=503, detail={
            "code": "general_task_inactive", "recovery_action": "restore_general_task_service",
            "operator_visible": True,
        })
    return tasks, source, source.jobs



async def _repo_repair_public_recovery_projection(tasks, source, jobs, *, job_id, owner, projection):
    """Current public-owner metadata; dispatch never consumes this field."""
    from src.api import workflows as _wf
    from src.workflows.repo_repair_source import repository_source_root
    from src.workflows.repo_repair_source_recovery import (
        RepositorySourceRecoveryError, RepositorySourceRecoveryProjection,
        repository_source_recovery_projection,
    )

    if any(actual is not expected for actual, expected in zip(
            _wf._repo_repair_source_owner(), (tasks, source, jobs))):
        raise RepositorySourceRecoveryError("repository_source_recovery_owner_changed")
    async with jobs._session() as db:
        run = await jobs._fetch(db, job_id)
        if (projection["job_id"] != job_id or projection["revision"] != run.revision
                or projection["status"] != run.status):
            raise RepositorySourceRecoveryError("repository_source_recovery_stale")
        if not await repository_source_root(db, job_id=job_id, owner=owner):
            raise RepositorySourceRecoveryError("repository_source_recovery_owner_changed")
        # The original metadata owner validates the exact latest protected
        # registration and reservation against this freshly loaded Root.
        current = repository_source_recovery_projection(source, jobs, run)
        packet = projection["source_recovery"]
        if packet is None:
            if current is not None:
                raise RepositorySourceRecoveryError("original_producer_registration_changed")
            return projection
        parsed = RepositorySourceRecoveryProjection.model_validate(packet)
        if (current is None or parsed.physical_hold != current["physical_hold"]
                or parsed.original_result != current["original_result"]):
            raise RepositorySourceRecoveryError("original_producer_registration_changed")
        # A physical Pending proof may be stronger than durable discovery;
        # its original state/reason remain untouched by this metadata helper.
    if any(actual is not expected for actual, expected in zip(
            _wf._repo_repair_source_owner(), (tasks, source, jobs))):
        raise RepositorySourceRecoveryError("repository_source_recovery_owner_changed")
    return projection



async def _repo_repair_rows(
    job_id: str,
    operator: AuthenticatedOperator,
) -> tuple[RepoRepairSourcePacketRow | None, RepoRepairEgressConsentRow | None, RepoRepairProposalRow | None]:
    async with get_session() as db:
        packet = (
            await db.execute(
                select(RepoRepairSourcePacketRow)
                .where(
                    RepoRepairSourcePacketRow.workflow_run_id == job_id,
                    RepoRepairSourcePacketRow.owner_principal_id == str(operator.principal.principal_id),
                    RepoRepairSourcePacketRow.owner_session_id == str(operator.session_id),
                )
                .order_by(col(RepoRepairSourcePacketRow.created_at).desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        consent = (
            await db.execute(
                select(RepoRepairEgressConsentRow)
                .where(
                    RepoRepairEgressConsentRow.workflow_run_id == job_id,
                    RepoRepairEgressConsentRow.owner_principal_id == str(operator.principal.principal_id),
                    RepoRepairEgressConsentRow.owner_session_id == str(operator.session_id),
                )
                .order_by(col(RepoRepairEgressConsentRow.created_at).desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        proposal = (
            await db.execute(
                select(RepoRepairProposalRow)
                .where(
                    RepoRepairProposalRow.workflow_run_id == job_id,
                    RepoRepairProposalRow.owner_principal_id == str(operator.principal.principal_id),
                    RepoRepairProposalRow.owner_session_id == str(operator.session_id),
                )
                .order_by(col(RepoRepairProposalRow.created_at).desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        for row in (packet, consent, proposal):
            if row is not None:
                db.expunge(row)
        return packet, consent, proposal



def _repo_repair_output_tokens() -> int:
    from src.model_fabric.near_tee_vertical import repository_repair_output_tokens
    try:
        return repository_repair_output_tokens(4096)
    except Exception:
        return 4096



def _repo_repair_egress_facts(consent: RepoRepairEgressConsentRow | None, upstream: str | None) -> dict[str, Any]:
    """The model and the plaintext disclosure the operator approves (#1195).

    Before a consent: the current slot's model. After one: the model only
    while the slot is still the exact route that consent pinned.
    """
    from src.model_fabric.near_tee_vertical import repository_repair_egress_disclosure, repository_repair_model

    if consent is None:
        model = repository_repair_model()
    else:
        upstream = consent.effective_upstream
        model = (repository_repair_model(consented_route_digest=consent.request_route_digest)
                 if consent.request_route_digest else None)
    return {"effective_model_id": model, "provider_plaintext_disclosure": repository_repair_egress_disclosure(upstream)}



def _repo_repair_route_metadata() -> tuple[str | None, str | None]:
    """Read the effective governed route without contacting a provider."""

    try:
        from src.workflows.repo_repair import repo_repair_effective_route

        # #1184: the NEAR TEE text slot serving repository_repair (#1111), or none.
        return repo_repair_effective_route()
    except Exception:
        return None, None



async def _resume_repo_repair_board_attempt(
    job_id: str,
    operator: AuthenticatedOperator,
) -> None:
    """Reacquire the same suspended WorkBoard attempt under its next fence."""

    async with get_session() as db:
        task = (
            await db.execute(
                select(WorkBoardTask).where(
                    WorkBoardTask.capability_id == "engineering.repo-repair.v1",
                    WorkBoardTask.owner_principal_id == str(operator.principal.principal_id),
                    WorkBoardTask.owner_session_id == str(operator.session_id),
                    WorkBoardTask.status == "blocked",
                    col(WorkBoardTask.block_reason).in_(("repo_repair_code_egress_review", "review_repo_repair_proposal")),
                )
            )
        ).scalars().all()
        candidates: list[tuple[WorkBoardTask, WorkBoardAttempt]] = []
        for candidate in task:
            attempt = (
                await db.execute(
                    select(WorkBoardAttempt).where(
                        WorkBoardAttempt.task_id == candidate.task_id,
                        WorkBoardAttempt.workflow_run_id == job_id,
                        col(WorkBoardAttempt.ended_at).is_(None),
                    )
                )
            ).scalar_one_or_none()
            if attempt is not None:
                candidates.append((candidate, attempt))
        if not candidates:
            raise BoardError("repair_board_attempt_missing", "The repair board attempt is unavailable")
        candidate, attempt = candidates[0]
        if attempt.lease_owner is not None or attempt.lease_expires_at is not None:
            return
        repository = WorkBoardRepository()
        await repository.resume_routine_attempt_for_operator_recovery(
            db,
            candidate.task_id,
            attempt.attempt_id,
            expected_revision=int(candidate.task_revision),
            previous_fence=int(attempt.fencing_token),
            next_fence=int(attempt.fencing_token) + 1,
            lease_owner="service:work-board",
            lease_seconds=300,
            workflow_run_id=job_id,
            actor_principal_id=str(operator.principal.principal_id),
            actor_session_id=str(operator.session_id),
            capability_id="engineering.repo-repair.v1",
        )



async def _safe_repo_repair_projection(
    job_id: str,
    job: Mapping[str, Any],
    *,
    operator: AuthenticatedOperator,
    packet: RepoRepairSourcePacketRow | None = None,
    consent: RepoRepairEgressConsentRow | None = None,
    proposal: RepoRepairProposalRow | None = None,
) -> dict[str, Any]:
    from src.api import workflows as _wf
    raw_authority = job.get("declared_authority")
    authority = raw_authority if isinstance(raw_authority, Mapping) else {}
    preflight = None
    raw_checkpoints = job.get("checkpoints")
    checkpoints = raw_checkpoints if isinstance(raw_checkpoints, list) else []
    for item in checkpoints:
        if isinstance(item, Mapping) and item.get("checkpoint_id") in {"repo-repair-preflight", f"repo-repair-preflight:{job_id}"}:
            if isinstance(item.get("payload"), Mapping):
                preflight = dict(item["payload"])
    # The durable authority keeps the exact raw posture and digest used by
    # approval/dispatch.  Build only an additive public display copy here so
    # a minimal Docker receipt cannot poison the strict inspector contract.
    # This local import avoids making the settings API part of the workflow
    # module's import graph at startup.
    from src.api.settings import _executor_posture_projection

    executor_kind = str(authority.get("executor_kind") or "docker_rootless")
    raw_posture = authority.get("executor_posture")
    raw_posture = dict(raw_posture) if isinstance(raw_posture, Mapping) else {}
    preflight_receipt = preflight.get("receipt", preflight) if isinstance(preflight, Mapping) else None
    preparation_ready = isinstance(preflight_receipt, Mapping) and preflight_receipt.get("ok") is True
    public_preflight = dict(preflight_receipt) if isinstance(preflight_receipt, Mapping) else {
        "ok": False, "status": "blocked", "reason": "stored_preflight_unavailable",
    }
    if authority.get("sandbox_profile") == "repo-node24-npm-v1":
        public_preflight["status"] = str(public_preflight.get("status") or "blocked")
        public_preflight["evidence_basis"] = "recorded_job_preflight"
    display_posture, raw_posture = _executor_posture_projection(
        settings.repo_sandbox,
        {
            "ok": preparation_ready,
            "posture": raw_posture,
            "posture_digest": authority.get("executor_posture_digest"),
            "profile": authority.get("sandbox_profile") or raw_posture.get("profile"),
            "image_digest": (None if executor_kind == "local" and authority.get("sandbox_profile") == "repo-node24-npm-v1" else authority.get("sandbox_image_digest")),
        },
        executor_kind=executor_kind,
        limits_digest_value=(
            str(authority.get("sandbox_limits_digest"))
            if authority.get("sandbox_limits_digest")
            else None
        ),
    )
    approval_id = str(getattr(proposal, "approval_id", None) or authority.get("approval_id") or "") or None
    approval_projection: dict[str, Any] | None = None
    if approval_id:
        # Pending approvals are operator-visible metadata.  Read only the
        # exact owner-bound approval named by the proposal; never expose its
        # details JSON or any private source/model payload.
        approval = await _wf.approval_repository.get(approval_id)
        if approval is not None:
            try:
                approval_details = json.loads(getattr(approval, "details_json", None) or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                approval_details = {}
            if not isinstance(approval_details, Mapping):
                approval_details = {}
            approval_projection = {
                "approval_id": approval_id,
                "status": str(getattr(approval, "status", "") or "unknown"),
                "tool_name": str(getattr(approval, "tool_name", "") or ""),
                "action": str(getattr(approval, "action", "") or ""),
                "expires_at": _utc_datetime(approval_expires_at).isoformat()
                if (approval_expires_at := getattr(approval, "expires_at", None)) is not None else None,
                "executor_kind": str(approval_details.get("executor_kind") or authority.get("executor_kind") or "docker_rootless"),
                "executor_profile": str(approval_details.get("executor_profile") or authority.get("executor_profile") or ""),
                "executor_posture_digest": str(approval_details.get("executor_posture_digest") or authority.get("executor_posture_digest") or ""),
                "required_permissions": [
                    str(item)
                    for item in (approval_details.get("required_permissions") or authority.get("required_permissions") or [])
                ],
                "local_host_execution_required": bool(
                    approval_details.get("local_host_execution_required")
                    if "local_host_execution_required" in approval_details
                    else authority.get("local_host_execution_required", False)
                ),
            }
    status = str(job.get("status") or "blocked")
    process_cleanup = None
    if authority.get("sandbox_profile") == "repo-node24-npm-v1" and status == "unknown_external_effect":
        process_cleanup = {"status": "unverified", "physical_capacity_released": False,
                           "cleanup_receipt_verified": False, "readback_scope": None}
        try:
            from src.workflows.repo_repair import _authority_digest, _proposal_authority_payload

            if proposal is None or _authority_digest(_proposal_authority_payload(proposal)) != proposal.authority_digest:
                raise RepoSandboxError("repository repair immutable proposal authority changed")
            cleanup_authority = await _repo_change_recovery_authority(dict(job))
            dispatch_ok, _, dispatch = _repo_change_dispatch_contract(dict(job), cleanup_authority)
            if dispatch_ok and dispatch is not None:
                process_cleanup = await _wf.durable_job_repository.node_process_cleanup_projection(
                    job_id, expected_revision=int(job["revision"]), original_dispatch=dispatch,
                )
        except (DurableJobError, RepoSandboxError, OSError, ValueError, TypeError):
            pass
    reason = str(job.get("failure_reason") or "")
    raw_effects = job.get("effects")
    effects = raw_effects if isinstance(raw_effects, list) else []
    raw_artifacts = job.get("artifacts")
    artifacts = raw_artifacts if isinstance(raw_artifacts, list) else []
    safe_artifacts = [
        {
            "artifact_id": item.get("artifact_id"),
            "file_path": item.get("file_path"),
            "artifact_type": item.get("artifact_type"),
            "content_sha256": item.get("content_sha256"),
        }
        for item in artifacts
        if isinstance(item, Mapping)
        and isinstance(item.get("file_path"), str)
        and str(item.get("file_path")).startswith(f"artifacts/repo-repair/{job_id}/")
    ]
    readback = next(
        (
            {
                "receipt_kind": item.get("receipt_kind"),
                "status": item.get("status"),
                "readback_id": item.get("readback_id"),
                "target_path": item.get("target_path"),
                "content_sha256": item.get("content_sha256") or item.get("target_digest"),
                "verified": bool((item.get("details") or {}).get("verified")) if isinstance(item.get("details"), Mapping) else False,
                "verified_at": item.get("verified_at"),
            }
            for item in reversed(effects)
            if isinstance(item, Mapping)
            and str(item.get("receipt_kind") or "") == "readback"
            and str(item.get("target_path") or "").startswith(f"artifacts/repo-repair/{job_id}/")
        ),
        None,
    )
    if reason == "repo_repair_code_egress_review":
        recovery_action = "review_code_egress"
    elif reason == "review_repo_repair_proposal" or status == "awaiting_approval":
        recovery_action = "review_repo_repair_proposal"
    elif status in {"unknown_external_effect", "cost_liability"}:
        recovery_action = "reconcile_external_effect"
    elif status == "blocked":
        recovery_action = (
            "restore_local_workspace"
            if str(authority.get("executor_kind") or "docker_rootless") == "local"
            else "restore_executor_prerequisite"
        )
    else:
        recovery_action = "dispatcher_will_resume_same_root"
    return {
        "job_id": job_id,
        "status": status,
        "owner_principal_id": str(operator.principal.principal_id),
        "operator_session_id": str(operator.session_id),
        "task_id": authority.get("task_id"),
        "attempt_id": authority.get("attempt_id"),
        "workflow_run_id": job_id,
        "goal_id": job.get("goal_id"),
        "goal_revision": job.get("goal_revision"),
        "revision": job.get("revision"),
        "authority_digest": job.get("authority_digest"),
        "input_digest": job.get("input_digest"),
        "run_fingerprint": job.get("run_fingerprint"),
        "capability_id": "engineering.repo-repair.v1",
        "capability_version": job.get("capability_version"),
        "executor_kind": executor_kind,
        "executor_profile": authority.get("executor_profile"),
        "executor_posture": display_posture,
        "executor_posture_raw": raw_posture,
        "executor_posture_digest": authority.get("executor_posture_digest"),
        "executor_posture_digest_basis": "executor_posture_raw",
        "required_permissions": list(authority.get("required_permissions") or []),
        "local_host_execution_required": bool(authority.get("local_host_execution_required")),
        "limits": authority.get("limits") if isinstance(authority.get("limits"), Mapping) else {},
        "preflight": public_preflight,
        "preflight_raw": preflight,
        "preparation_ready": preparation_ready,
        "execution_ready": preparation_ready and executor_kind != "local",
        "source_packet": (
            {
                "packet_id": packet.id,
                "state": packet.state,
                "repository_ref": packet.repository_ref,
                "base_snapshot_sha256": packet.base_snapshot_digest,
                "source_manifest_sha256": packet.source_manifest_digest,
                "artifact_sha256": packet.artifact_sha256,
                "revision": int(packet.revision),
            }
            if packet is not None
            else None
        ),
        "egress": (
            {
                "consent_id": consent.id,
                "revision": int(consent.revision),
                "runtime_path": consent.runtime_path,
                "effective_profile_id": consent.effective_profile_id,
                "effective_upstream": consent.effective_upstream,
                **_repo_repair_egress_facts(consent, None),
                "maximum_input_bytes": int(consent.maximum_input_bytes),
                "maximum_output_tokens": int(consent.maximum_output_tokens),
                "expires_at": _utc_datetime(consent.expires_at).isoformat(),
                "state": consent.state,
            }
            if consent is not None
            else None
        ),
        "proposal": (
            {
                "proposal_id": proposal.proposal_id,
                "status": proposal.status,
                "revision": int(proposal.revision),
                "base_snapshot_digest": proposal.base_snapshot_digest,
                "source_digest": proposal.source_digest,
                "model_profile_id": proposal.model_profile_id,
                "patch_sha256": proposal.patch_sha256,
                "approval_id": proposal.approval_id,
                "expires_at": _utc_datetime(proposal.expires_at).isoformat(),
                "safe_metadata": json.loads(proposal.safe_metadata_json or "{}"),
            }
            if proposal is not None
            else None
        ),
        "execution": {
            "artifacts": safe_artifacts,
            "readback": readback,
            "process_cleanup": process_cleanup,
            "memory_status": "no_learning",
            "provider_contacted": proposal is not None,
        },
        "approval_id": approval_id,
        "approval": approval_projection,
        "memory_status": "no_learning",
        "recovery_action": recovery_action,
        "operator_visible": True,
    }



_DELEGATABLE_SOURCE_RECOVERY_CODES = frozenset({
    "repository_source_recovery_unavailable",
    "original_producer_registration_missing",
})



def _has_live_repo_producer(source: Any, job_id: str) -> bool:
    lanes = getattr(source, "_iterative_lanes", None) or {}
    if lanes.get(job_id) is not None:
        return True
    process_jobs = getattr(source, "_iterative_process_jobs", None) or {}
    matched_iterations = {
        str(iteration_id)
        for iteration_id, tracked_job in process_jobs.items()
        if getattr(tracked_job, "job_id", None) == job_id
    }
    for attr in ("_iterative_process_callbacks", "_iterative_model_callbacks"):
        callbacks = getattr(source, attr, None) or {}
        for key, callback in callbacks.items():
            if callback is None:
                continue
            done_fn = getattr(callback, "done", None)
            if callable(done_fn) and done_fn():
                continue
            key_str = str(key)
            raw_key = key_str.removeprefix("quarantine:")
            if (
                key_str == job_id
                or raw_key == job_id
                or raw_key in matched_iterations
                or getattr(callback, "job_id", None) == job_id
            ):
                return True
    return False

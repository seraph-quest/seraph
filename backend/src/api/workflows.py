"""Workflows API — list, toggle, reload reusable multi-step workflows."""

from collections.abc import Mapping
import asyncio
from datetime import (
    datetime,
    timezone,
)
import json
import logging
import re
from typing import Any
from fastapi import (
    APIRouter,
    HTTPException,
    Query,
    Request,
    Response,
)
from sqlalchemy import or_
from sqlmodel import (
    col,
    select,
)
from config.settings import settings
from src.api.capabilities import _require_authenticated_capability_operator
from src.api.chat import (
    _begin_rest_revocation_watch,
    _end_rest_revocation_watch,
    _ensure_rest_authorized,
)
from src.agent.session import session_manager
from src.agent.factory import get_base_tools_and_active_skills
from src.approval.repository import approval_repository
from src.approval.runtime import (
    reset_runtime_context,
    set_runtime_context,
)
from src.audit.repository import audit_repository
from src.audit.runtime import log_integration_event
from src.auth.cancellation import (
    RuntimeRevokedError,
    assert_runtime_not_revoked,
)
from src.auth.service import bind_operator_principal
from src.db.engine import get_session
from src.db.models import (
    Goal,
    RepoRepairProposal as RepoRepairProposalRow,
    WorkBoardAttempt,
    WorkBoardTask,
    WorkflowRunState,
)
from src.extensions.workflow_runtimes import list_workflow_runtime_inventory
from src.observer.manager import context_manager
from src.extensions.workspace_package import save_workspace_contribution
from src.execution.repo_sandbox import (
    RepoSandboxError,
    RootlessDockerRepoSandbox,
    build_repo_repair_executor,
)
from src.guardian.goal_conditioned_loop import _persist_receipt_compat
from src.goals.repository import goal_repository
from src.tools.policy import get_current_tool_policy_mode
from src.workflows.manager import (
    _workflow_canonical_lease_owner,
    workflow_manager,
)
from src.workflows.durable_state import (
    _safe_operator_recovery_target,
    workflow_state_repository,
)
from src.workflows.job_runtime import (
    DurableJobError,
    DurableJobTransitionError,
    _canonical_reconciliation_receipt,
    durable_job_repository,
)
from src.work_board.repository import (
    BoardError,
    WorkBoardOwner,
    _utc_datetime,
)

from src.api.workflows_models import (
    RepoChangeCancelRequest,
    RepoChangePreviewRequest,
    RepoChangeResumeRequest,
    RepoChangeRetryRequest,
    RepoRepairEgressConsentRequest,
    RepoRepairResumeRequest,
    RepoSourceRecoveryRequest,
    UpdateWorkflowRequest,
    WorkflowDraftRequest,
    WorkflowResumePlanRequest,
    WorkflowRunControlRequest,
    _WORKFLOW_FILENAME_RE,
)
from src.api.workflows_projections import (
    _BROWSER_PREVIEW_ALLOWED_ATTRIBUTES,
    _BROWSER_PREVIEW_CHECK_KINDS,
    _BROWSER_PREVIEW_DIGEST_RE,
    _BROWSER_PREVIEW_MAX_CHECKS,
    _BROWSER_PREVIEW_PATH_RE,
    _BROWSER_PREVIEW_STATUS_UNAVAILABLE,
    _CALENDAR_RESULT_DIGEST_RE,
    _CALENDAR_RESULT_PATH_RE,
    _CALENDAR_RESULT_STATUS_UNAVAILABLE,
    _PRIVATE_BOARD_RECEIPT_TOKENS,
    _SAFE_BOARD_JOB_ID,
    _SAFE_BOARD_REASON_CODES,
    _WORKFLOW_ARTIFACT_SECRET_NAMES,
    _WORKFLOW_ARTIFACT_SECRET_NAME_TOKENS,
    _WORKFLOW_ARTIFACT_SECRET_PARTS,
    _WORKFLOW_ARTIFACT_SECRET_SUFFIXES,
    _WORKFLOW_SAFE_ARTIFACT_DIGEST_RE,
    _WORKFLOW_SAFE_ARTIFACT_ID_RE,
    _WORKFLOW_SAFE_TOKEN_RE,
    _bounded_lineage_expansion,
    _browser_preview_checks,
    _browser_preview_cleanup_verified,
    _browser_preview_digest,
    _browser_preview_extracts,
    _browser_preview_projection,
    _browser_preview_safe_text,
    _browser_preview_safe_url,
    _calendar_result_digest,
    _calendar_result_list,
    _calendar_result_projection,
    _calendar_result_text,
    _safe_board_failure_reason,
    _safe_board_job_projection,
    _safe_board_job_receipts,
    _safe_board_job_reference,
    _safe_board_receipt_time,
    _safe_board_receipt_token,
    _safe_workflow_artifact_digest,
    _safe_workflow_artifact_id,
    _safe_workflow_artifact_path,
    _safe_workflow_count,
    _safe_workflow_step_id,
    _safe_workflow_token,
    _workflow_identity_digest,
)
from src.api.workflows_identity import (
    _WORKFLOW_CONTROL_ACTIONS,
    _WORKFLOW_IDENTITY_BOUND_ACTIONS,
    _WORKFLOW_INSPECTION_ACTIONS,
    _WORKFLOW_REPLAY_ACTIONS,
    _WORKFLOW_REPLAY_BLOCK_REASONS,
    _WORKFLOW_SAFE_REFUSAL_CODES,
    _approval_context_changed_fields,
    _approval_context_surface_summary,
    _as_record,
    _canonical_lease_projection,
    _canonical_workflow_projection_input,
    _ensure_workflow_manager_workspace_extensions_loaded,
    _extract_artifact_paths,
    _is_typed_workflow_run,
    _normalize_approval_context,
    _normalize_credential_egress_policies,
    _normalize_source_systems,
    _normalize_string_list,
    _normalize_trust_partition,
    _positive_json_integer,
    _record_workflow_route_receipt,
    _resolve_workflow_file_name,
    _safe_canonical_receipt_projection,
    _safe_markdown_filename,
    _safe_workflow_action,
    _safe_workflow_action_handle,
    _safe_workflow_artifact_projection,
    _safe_workflow_http_detail,
    _safe_workflow_identity,
    _safe_workflow_receipt,
    _safe_workflow_refusal_detail,
    _safe_workflow_resume_plan,
    _safe_workflow_run_projection,
    _safe_workflow_step_record,
    _validate_workflow_action_handle,
    _validate_workflow_content,
    _workflow_authority_budget_microusd,
    _workflow_canonical_plan_revision,
    _workflow_conversation_id,
    _workflow_current_approval_context,
    _workflow_current_goal_binding_detail,
    _workflow_extension_snapshot,
    _workflow_identity_binding_detail,
    _workflow_name_from_tool,
    _workflow_operator_owner,
    _workflow_operator_session_id,
    _workflow_owner_is_bound,
    _workflow_recovery_identity_detail,
    _workflow_recovery_message,
    _workflow_replay_block_detail,
    _workflow_requested_step_id,
    _workflow_run_identity_value,
    _workflow_runtime_approval_contexts,
    _workflow_session_fence,
    _workflow_surface_maps,
    _workflow_trust_boundary_payload,
)
from src.api.workflows_runs import (
    _approval_projection_key,
    _control_typed_workflow_run,
    _find_workflow_run_for_control,
    _list_workflow_runs,
    _load_typed_workflow_run_for_control,
    _load_workflow_events_for_identity,
    _parse_run_identity,
    _resolve_resume_step_id,
    _resume_checkpoint_label,
    _serialize_audit_event,
    _step_recovery_hint,
    _step_recovery_recommended_actions,
    _timeline_entries_for_run,
    _typed_workflow_control_detail,
    _workflow_approval_expiry,
    _workflow_approval_matches_identity,
    _workflow_approval_value,
    _workflow_boundary_blocked,
    _workflow_branch_lineage,
    _workflow_checkpoint_candidates,
    _workflow_continue_message_allowed,
    _workflow_event_fingerprint,
    _workflow_identity_discriminator,
    _workflow_identity_fields,
    _workflow_parent_recovery_metadata,
    _workflow_projection_key,
    _workflow_projection_prefix,
    _workflow_repair_surface_allowed,
    _workflow_replay_draft,
    _workflow_replay_policy,
    _workflow_replay_recommended_actions,
    _workflow_resume_plan,
    _workflow_resume_surface_allowed,
    _workflow_retry_from_step_draft,
    _workflow_run_approval_key,
    _workflow_run_discriminator,
    _workflow_runtime_statuses,
    _workflow_unique_approval,
    workflow_surface_continue_message,
    workflow_surface_recommended_actions,
    workflow_surface_replay_draft,
    workflow_surface_resume_metadata,
)
from src.api.workflows_repo_change import (
    _REPO_CHANGE_APPROVAL_TTL_SECONDS,
    _REPO_CHANGE_CAPABILITY_VERSION,
    _REPO_CHANGE_JOB_KIND,
    _REPO_CHANGE_JOB_TTL_SECONDS,
    _REPO_CHANGE_RECOVERY_LEASE,
    _REPO_CHANGE_SERVICE_LEASE,
    _build_repo_repair_executor_compat,
    _build_repo_repair_executor_for_authority,
    _execute_repo_change_claimed,
    _execute_repo_change_claimed_inner,
    _preflight_approved_executor_for_cleanup,
    _record_repo_change_goal_outcome,
    _repo_change_candidate_plan_matches,
    _repo_change_cleanup_proven,
    _repo_change_dispatch_checkpoint,
    _repo_change_dispatch_checkpoint_envelope,
    _repo_change_dispatch_contract,
    _repo_change_dispatch_payload,
    _repo_change_dispatch_reserved,
    _repo_change_error_code,
    _repo_change_execution_authority,
    _repo_change_execution_failure_status,
    _repo_change_job_id,
    _repo_change_local_finalize_pending,
    _repo_change_normalize_base_digest,
    _repo_change_open_workspace_file,
    _repo_change_patch_candidates,
    _repo_change_patch_error_code,
    _repo_change_patch_path,
    _repo_change_patch_read_blocked,
    _repo_change_read_patch,
    _repo_change_reconcile_verified_local_result,
    _repo_change_record_cancel_cleanup,
    _repo_change_recovery_authority,
    _repo_change_repository_ref_for_compare,
    _repo_change_reserve_cancel_cleanup,
    _repo_change_safe_relative,
    _repo_change_settle_cancelled_sandbox,
    _repo_change_settle_reserved_cancel,
    _repo_change_terminal_action,
    _repo_change_track_sandbox_call,
    _repo_change_verify_persisted_artifact,
    _repo_change_workspace_root,
    _repo_change_write_artifact,
    _repo_repair_error,
    _require_repository_capability_http,
    _resolve_repo_change_candidate,
    _validate_repo_test_args,
    authenticate_repo_change_operator,
)
from src.api.workflows_repo_change_ops import (
    _preview_repo_change_for_operator,
    _recover_repo_change_after_restart,
    _recover_repo_change_after_restart_inner,
    _recover_repo_change_preview_job,
    _repo_change_reconcile_node_process_cleanup,
    _resolve_repo_repair_proposal,
    _resume_verified_repo_execution,
    _run_repo_change_after_approval,
    cancel_repo_change_for_authenticated_operator,
)
from src.api.workflows_repo_repair import (
    _DELEGATABLE_SOURCE_RECOVERY_CODES,
    _has_live_repo_producer,
    _owned_repo_repair_job,
    _repo_repair_egress_facts,
    _repo_repair_output_tokens,
    _repo_repair_public_recovery_projection,
    _repo_repair_route_metadata,
    _repo_repair_rows,
    _repo_repair_source_owner,
    _repo_repair_source_root,
    _resume_repo_repair_board_attempt,
    _safe_repo_repair_projection,
)

router = APIRouter()



logger = logging.getLogger(__name__)



_REPO_CHANGE_INFLIGHT_TASKS: dict[str, asyncio.Task[Any]] = {}



@router.post("/workflows/repo-repair/{job_id}/source-recovery")
async def recover_repo_repair_source(
    job_id: str,
    req: RepoSourceRecoveryRequest,
    request: Request,
    response: Response,
):
    operator = _require_authenticated_capability_operator(request)
    safe_job_id, _job = await _owned_repo_repair_job(job_id, operator)
    from src.workflows.repo_repair_source_recovery import (
        RepositorySourceRecoveryError, recover_original_repository_cleanup,
    )
    source: Any = None
    try:
        if not await _repo_repair_source_root(safe_job_id, operator):
            raise RepositorySourceRecoveryError("repository_source_recovery_unavailable")
        _tasks, source, jobs = _repo_repair_source_owner()
        return await recover_original_repository_cleanup(source, jobs,
            job_id=safe_job_id, owner=WorkBoardOwner(
                principal_id=str(operator.principal.principal_id), session_id=str(operator.session_id)),
            expected_job_revision=req.expected_job_revision, action=req.action)
    except RepositorySourceRecoveryError as exc:
        restart_orphans = getattr(source, "_restart_orphans", None) if source is not None else None
        if (
            exc.code in _DELEGATABLE_SOURCE_RECOVERY_CODES
            and restart_orphans is not None
            and safe_job_id in restart_orphans
            and not _has_live_repo_producer(source, safe_job_id)
        ):
            from sqlalchemy import select as sa_select
            from sqlmodel import col, desc
            from src.db.models import WorkBoardAttempt
            from src.execution import repo_restart_reconciler as reconciler_mod

            async with get_session() as db:
                open_attempt = (
                    await db.execute(
                        sa_select(WorkBoardAttempt)
                        .where(
                            col(WorkBoardAttempt.workflow_run_id) == safe_job_id,
                            col(WorkBoardAttempt.ended_at).is_(None),
                        )
                        .order_by(
                            desc(col(WorkBoardAttempt.created_at)),
                            desc(col(WorkBoardAttempt.attempt_id)),
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
            try:
                receipt = await reconciler_mod.repo_restart_reconciler.reconcile_run(
                    owner_principal_id=str(operator.principal.principal_id),
                    job_id=safe_job_id,
                    expected_job_revision=req.expected_job_revision,
                    task_id=open_attempt.task_id if open_attempt is not None else None,
                    attempt_id=open_attempt.attempt_id if open_attempt is not None else None,
                    action=req.action,
                    source_service=source,
                    jobs=getattr(source, "jobs", None),
                )
                response.headers["Cache-Control"] = "no-store"
                return receipt.model_dump(mode="json")
            except reconciler_mod.RepoRestartRecoveryError as rec_exc:
                raise HTTPException(status_code=rec_exc.status_code, detail={
                    "code": rec_exc.code.value,
                    "message": rec_exc.message,
                    "details": rec_exc.details,
                    "operator_visible": True,
                    "no_learning": True,
                }) from rec_exc
        raise HTTPException(status_code=exc.status_code, detail={
            "code": exc.code, "operator_visible": True, "no_learning": True,
        }) from exc
    except HTTPException:
        raise
    except (DurableJobError, ValueError, BoardError) as exc:
        raise HTTPException(status_code=409, detail={
            "code": "repository_source_recovery_blocked", "operator_visible": True, "no_learning": True,
        }) from exc
    except Exception as exc:
        raise _repo_repair_error(exc) from exc



@router.get("/workflows/repo-repair/{job_id}/source-preview")
async def get_repo_repair_source_preview(job_id: str, request: Request):
    operator = _require_authenticated_capability_operator(request)
    safe_job_id, job = await _owned_repo_repair_job(job_id, operator)
    try:
        source_root = await _repo_repair_source_root(safe_job_id, operator)
    except HTTPException:
        raise
    except Exception as exc:
        raise _repo_repair_error(exc) from exc
    if source_root:
        from src.workflows.repo_repair_source import repository_source_preview

        _tasks, source, jobs = _repo_repair_source_owner()
        try:
            return await repository_source_preview(
                source,
                jobs,
                job_id=safe_job_id,
                owner=WorkBoardOwner(
                    principal_id=str(operator.principal.principal_id),
                    session_id=str(operator.session_id),
                ),
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise _repo_repair_error(exc) from exc
    packet, consent, proposal = await _repo_repair_rows(safe_job_id, operator)
    if packet is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "repair_source_packet_unavailable", "recovery_action": "reconcile_source_packet", "operator_visible": True},
        )
    from src.workflows.repo_repair import REPO_REPAIR_RUNTIME_PATH, RepoRepairService

    service = RepoRepairService()
    packet_projection = service._packet_result(packet)
    try:
        raw = service._read_private_artifact(packet_projection.artifact_ref, expected_digest=packet_projection.artifact_sha256)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, Mapping) or str(payload.get("packet_id")) != str(packet.id):
            raise ValueError("source packet identity changed")
        files = payload.get("files")
        if not isinstance(files, list):
            raise ValueError("source packet file list is unavailable")
        selected_files = []
        for item in files:
            if not isinstance(item, Mapping):
                raise ValueError("source packet file metadata is invalid")
            selected_files.append({
                "path": str(item.get("path") or ""),
                "size_bytes": int(item.get("size_bytes") or 0),
                "sha256": str(item.get("sha256") or ""),
                "text": str(item.get("text") or ""),
            })
    except Exception as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "repair_source_packet_unavailable", "recovery_action": "reconcile_source_packet", "operator_visible": True},
        ) from exc
    profile, upstream = _repo_repair_route_metadata()
    return {
        "job_id": safe_job_id,
        "status": job.get("status"),
        "recovery_action": "review_code_egress" if job.get("status") == "paused" else "review_repo_repair_proposal",
        "source_packet": {
            "packet_id": packet.id,
            "state": packet.state,
            "repository_ref": packet.repository_ref,
            "base_snapshot_sha256": packet.base_snapshot_digest,
            "source_manifest_sha256": packet.source_manifest_digest,
            "artifact_sha256": packet.artifact_sha256,
            "selected_files": selected_files,
            "omissions": [],
            "revision": int(packet.revision),
        },
        "egress": {
            # #1111: the consent's own recorded route (``strategist_agent`` before
            # #1111); a new consent names ``repository_repair``.
            "runtime_path": consent.runtime_path if consent is not None else REPO_REPAIR_RUNTIME_PATH,
            "effective_profile_id": consent.effective_profile_id if consent is not None else profile,
            "effective_upstream": consent.effective_upstream if consent is not None else upstream,
            **_repo_repair_egress_facts(consent, upstream),
            "maximum_input_bytes": 64 * 1024,
            # #1184: the NEAR TEE slot's output bound (the body never asks for more).
            "maximum_output_tokens": _repo_repair_output_tokens(),
            "expires_at": consent.expires_at.isoformat() if consent is not None else None,
        },
        "provider_contacted": proposal is not None,
        "operator_visible": True,
    }



@router.post("/workflows/repo-repair/{job_id}/code-egress-consent")
async def grant_repo_repair_code_egress_consent(
    job_id: str,
    req: RepoRepairEgressConsentRequest,
    request: Request,
):
    operator = _require_authenticated_capability_operator(request)
    safe_job_id, job = await _owned_repo_repair_job(job_id, operator)
    try:
        source_root = await _repo_repair_source_root(safe_job_id, operator)
    except HTTPException:
        raise
    except Exception as exc:
        raise _repo_repair_error(exc) from exc
    if source_root:
        if not req.is_repository_iteration_variant:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "repair_iteration_consent_required",
                    "recovery_action": "refresh_source_preview",
                    "operator_visible": True,
                },
            )
        if req.acknowledged_selected_source is not True:
            raise HTTPException(status_code=422, detail={"code": "repair_source_acknowledgement_required"})
        for field_name in (
            "expected_iteration_id",
            "expected_preparation_digest",
            "expected_request_body_digest",
            "expected_request_route_digest",
            "expected_egress_envelope_digest",
            "expected_diagnostics_digest",
        ):
            value = getattr(req, field_name)
            if (
                not isinstance(value, str)
                or value.lower() != value
                or not re.fullmatch(r"[0-9a-f]{64}", value)
            ):
                raise HTTPException(
                    status_code=422,
                    detail={"code": f"{field_name}_invalid", "operator_visible": True},
                )
        general_task_service, source, jobs = _repo_repair_source_owner()
        from src.workflows.repo_repair_source import grant_repository_iteration_consent

        try:
            return await grant_repository_iteration_consent(
                source,
                jobs,
                job_id=safe_job_id,
                owner=WorkBoardOwner(
                    principal_id=str(operator.principal.principal_id),
                    session_id=str(operator.session_id),
                ),
                request=req,
                general_task_service=general_task_service,
                principal=operator.principal,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise _repo_repair_error(exc) from exc
    if req.acknowledged_selected_source is not True:
        raise HTTPException(status_code=422, detail={"code": "repair_source_acknowledgement_required"})
    if req.expected_model_id is None:
        raise HTTPException(status_code=422, detail={"code": "repair_model_confirmation_required",
                                                     "recovery_action": "refresh_source_preview", "operator_visible": True})
    for field_name, value in (
        ("source_packet_digest", req.source_packet_digest),
        ("expected_source_manifest_digest", req.expected_source_manifest_digest),
    ):
        if value.lower() != value or not _WORKFLOW_SAFE_ARTIFACT_DIGEST_RE.fullmatch(value):
            raise HTTPException(status_code=422, detail={"code": f"{field_name}_invalid"})
    try:
        if int(req.expected_job_revision) != int(job.get("revision") or 0):
            raise HTTPException(status_code=409, detail={"code": "repair_job_revision_stale", "recovery_action": "refresh_repair_status"})
        if str(job.get("status") or "") not in {"paused", "queued", "running"}:
            raise HTTPException(status_code=409, detail={"code": "repair_consent_state_invalid", "recovery_action": "refresh_repair_status"})
        packet, existing_consent, _proposal = await _repo_repair_rows(safe_job_id, operator)
        if packet is None:
            raise HTTPException(status_code=409, detail={"code": "repair_source_packet_unavailable", "recovery_action": "reconcile_source_packet"})
        if req.source_packet_digest != str(packet.artifact_sha256) or req.expected_source_manifest_digest != str(packet.source_manifest_digest):
            raise HTTPException(status_code=409, detail={"code": "repair_source_packet_binding_changed", "recovery_action": "refresh_source_preview"})
        from src.workflows.repo_repair import (
            REPO_REPAIR_MAX_CONSENT_TTL,
            RepoRepairService,
        )

        # #1184: code egress is consented only to the governed text slot
        # serving repository_repair (#1111): NEAR TEE or, under ADR-040, the
        # operator's own server (either receives the source as plaintext).
        observed_profile, observed_upstream = _repo_repair_route_metadata()
        if (observed_profile is None or observed_profile != req.expected_profile_id
                or observed_upstream not in {"near_tee", "own_server"}):
            # The recovery names the provider the text slot is on: the own
            # server is fixed in Settings → Model (check it again); NEAR keeps
            # its existing route action.
            raise HTTPException(status_code=409, detail={"code": "repair_model_route_blocked",
                "recovery_action": "check_own_server" if observed_upstream == "own_server" else "configure_near_tee_route"})
        authority = job.get("declared_authority") if isinstance(job.get("declared_authority"), Mapping) else {}
        task_id = str(authority.get("task_id") or "")
        attempt_id = str(authority.get("attempt_id") or "")
        goal_id = str(job.get("goal_id") or authority.get("goal_id") or "")
        goal_revision = int(job.get("goal_revision") or authority.get("goal_revision") or 0)
        now = datetime.now(timezone.utc)
        expires_at = now + REPO_REPAIR_MAX_CONSENT_TTL
        # Consent cannot outlive the already admitted durable root.  The
        # source service enforces the same boundary from canonical rows; cap
        # the API request before entering that transaction so a short goal
        # runtime remains usable.
        lease = job.get("lease") if isinstance(job.get("lease"), Mapping) else {}
        for raw_boundary in (job.get("deadline_at"), lease.get("expires_at")):
            if isinstance(raw_boundary, datetime):
                boundary = raw_boundary if raw_boundary.tzinfo is not None else raw_boundary.replace(tzinfo=timezone.utc)
            elif isinstance(raw_boundary, str) and raw_boundary.strip():
                try:
                    boundary = datetime.fromisoformat(raw_boundary.replace("Z", "+00:00"))
                except ValueError:
                    boundary = None
                if boundary is not None and boundary.tzinfo is None:
                    boundary = boundary.replace(tzinfo=timezone.utc)
            else:
                boundary = None
            if boundary is not None:
                expires_at = min(expires_at, boundary.astimezone(timezone.utc))
        if expires_at <= now:
            raise HTTPException(
                status_code=409,
                detail={"code": "repair_deadline_expired", "recovery_action": "reconcile_external_effect", "operator_visible": True},
            )
        # Use the API's owner-bound session factory so the consent write is
        # part of the same configured database boundary as job/board recovery
        # (and remains testable against an isolated store).
        consent = await RepoRepairService(session_factory=get_session).grant_egress_consent(
            owner=WorkBoardOwner(principal_id=str(operator.principal.principal_id), session_id=str(operator.session_id)),
            work_board_task_id=task_id,
            work_board_attempt_id=attempt_id,
            workflow_run_id=safe_job_id,
            packet=RepoRepairService._packet_result(packet),
            effective_profile_id=observed_profile,
            effective_upstream=observed_upstream,
            request_key=req.idempotency_key,
            expires_at=expires_at,
            expected_model_id=req.expected_model_id,
        )
        current = await durable_job_repository.get_job(safe_job_id)
        if current is None:
            raise DurableJobError("repair_durable_root_missing")
        if str(current.get("status") or "") == "paused":
            current = await durable_job_repository.resume_job(
                safe_job_id,
                expected_revision=int(current.get("revision") or 0),
                reason="repo_repair_code_egress_consented",
            )
        elif str(current.get("status") or "") not in {"queued", "running", "awaiting_approval"}:
            raise DurableJobTransitionError("repair durable root is not resumable after consent")
        try:
            await _resume_repo_repair_board_attempt(safe_job_id, operator)
        except BoardError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "repair_board_resume_required", "recovery_action": "retry_same_consent", "operator_visible": True},
            ) from exc
        current = await durable_job_repository.get_job(safe_job_id) or current
        return {
            "job_id": safe_job_id,
            "status": current.get("status"),
            "consent_id": consent.id,
            "consent_revision": int(consent.revision),
            "expires_at": consent.expires_at.isoformat(),
            "recovery_action": "dispatcher_will_resume_same_root",
            "operator_visible": True,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise _repo_repair_error(exc) from exc



@router.post("/workflows/repo-repair/{job_id}/resume")
async def resume_repo_repair(
    job_id: str,
    req: RepoRepairResumeRequest,
    request: Request,
):
    """Consume one exact repair approval and resume the same durable root."""

    operator = _require_authenticated_capability_operator(request)
    safe_job_id, job = await _owned_repo_repair_job(job_id, operator)
    try:
        source_root = await _repo_repair_source_root(safe_job_id, operator)
    except HTTPException:
        raise
    except Exception as exc:
        raise _repo_repair_error(exc) from exc
    if source_root:
        from src.workflows.repo_repair_source import execute_repository_iteration

        _tasks, source, jobs = _repo_repair_source_owner()
        try:
            return await execute_repository_iteration(
                source, jobs, job_id=safe_job_id,
                owner=WorkBoardOwner(principal_id=str(operator.principal.principal_id),
                    session_id=str(operator.session_id)),
                request=req, principal=operator.principal,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise _repo_repair_error(exc) from exc
    packet, consent, proposal = await _repo_repair_rows(safe_job_id, operator)
    if proposal is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "repair_proposal_unavailable", "recovery_action": "refresh_repair_status", "operator_visible": True},
        )
    if str(proposal.proposal_id) != str(req.proposal_id) or str(proposal.workflow_run_id) != safe_job_id:
        raise HTTPException(status_code=409, detail={"code": "repair_proposal_binding_changed", "recovery_action": "refresh_repair_status"})
    if int(proposal.revision) != int(req.expected_proposal_revision):
        raise HTTPException(status_code=409, detail={"code": "repair_proposal_revision_stale", "recovery_action": "refresh_repair_status"})
    if str(proposal.approval_id or "") != str(req.approval_id):
        raise HTTPException(status_code=409, detail={"code": "repair_approval_binding_changed", "recovery_action": "refresh_repair_status"})
    if _utc_datetime(proposal.expires_at) <= _utc_datetime(datetime.now(timezone.utc)):
        raise HTTPException(status_code=409, detail={"code": "repair_proposal_expired", "recovery_action": "create_fresh_repair"})
    from src.workflows.repo_repair import (
        REPO_REPAIR_APPROVAL_ACTION,
        REPO_REPAIR_APPROVAL_TOOL,
        _repair_approval_fingerprint,
    )

    approval = await approval_repository.get(req.approval_id)
    if approval is None:
        raise HTTPException(status_code=409, detail={"code": "approval_not_current", "recovery_action": "refresh_repair_status"})
    approval_consumed = str(approval.status or "") == "consumed"
    if (
        approval.owner_principal_id != str(operator.principal.principal_id)
        or approval.operator_session_id != str(operator.session_id)
        or approval.session_id not in {None, str(operator.session_id)}
        or str(approval.tool_name or "") != REPO_REPAIR_APPROVAL_TOOL
        or str(approval.action or "") != REPO_REPAIR_APPROVAL_ACTION
        or approval.expires_at is None
        or (
            not approval_consumed
            and (
                _utc_datetime(approval.expires_at) <= _utc_datetime(datetime.now(timezone.utc))
                or _utc_datetime(approval.expires_at) > _utc_datetime(proposal.expires_at)
            )
        )
    ):
        raise HTTPException(status_code=409, detail={"code": "approval_not_current", "recovery_action": "refresh_repair_status"})
    expected_fingerprint = _repair_approval_fingerprint(proposal, approval.expires_at)
    if approval_consumed:
        fingerprint_valid = (
            bool(proposal.approval_fingerprint)
            and str(approval.fingerprint or "") == str(proposal.approval_fingerprint)
        )
    else:
        fingerprint_valid = (
            bool(proposal.approval_fingerprint)
            and str(proposal.approval_fingerprint) == expected_fingerprint
            and str(approval.fingerprint or "") == expected_fingerprint
        )
    if not fingerprint_valid:
        raise HTTPException(status_code=409, detail={"code": "approval_not_current", "recovery_action": "refresh_repair_status"})

    current = await durable_job_repository.get_job(safe_job_id)
    if current is None:
        raise HTTPException(status_code=404, detail={"code": "repo_repair_job_not_found"})
    if int(current.get("revision") or 0) != int(req.expected_job_revision):
        # A completed first request is replayable only when its exact durable
        # approval receipt carries the same request key.  A caller may not use
        # a stale revision to select another root or approval.
        if str(current.get("status") or "") not in {"queued", "running", "succeeded", "failed", "blocked", "unknown_external_effect", "cost_liability"}:
            raise HTTPException(status_code=409, detail={"code": "repair_job_revision_stale", "recovery_action": "refresh_repair_status"})

    status = str(current.get("status") or "")
    effects = current.get("effects") if isinstance(current.get("effects"), list) else []
    resume_effect = next(
        (
            item for item in effects
            if isinstance(item, Mapping)
            and item.get("kind") == "approval_resume"
            and str(item.get("approval_id") or "") == str(req.approval_id)
        ),
        None,
    )
    if status in {"queued", "running", "succeeded", "failed", "blocked", "unknown_external_effect", "cost_liability"}:
        if not isinstance(resume_effect, Mapping):
            raise HTTPException(status_code=409, detail={"code": "repair_resume_receipt_missing", "recovery_action": "reconcile_external_effect"})
        stored_key = str(resume_effect.get("request_idempotency_key") or "")
        if stored_key != str(req.idempotency_key):
            raise HTTPException(status_code=409, detail={"code": "repair_resume_idempotency_conflict", "recovery_action": "refresh_repair_status"})
        packet, consent, proposal = await _repo_repair_rows(safe_job_id, operator)
        return await _safe_repo_repair_projection(
            safe_job_id,
            current,
            operator=operator,
            packet=packet,
            consent=consent,
            proposal=proposal,
        )
    if status != "awaiting_approval":
        raise HTTPException(status_code=409, detail={"code": "repair_resume_state_invalid", "recovery_action": "refresh_repair_status"})
    if str(approval.status or "") != "approved":
        raise HTTPException(status_code=409, detail={"code": "approval_not_current", "recovery_action": "approve_exact_repair_proposal"})

    owner_principal_id = str(operator.principal.principal_id)
    operator_session_id = str(operator.session_id)
    durable_owner = current.get("owner") if isinstance(current.get("owner"), Mapping) else {}
    authority = current.get("declared_authority") if isinstance(current.get("declared_authority"), Mapping) else {}
    expires_at = _utc_datetime(approval.expires_at).timestamp()
    receipt = {
        "status": "approved",
        "authenticated": True,
        "operator_principal_id": owner_principal_id,
        "operator_session_id": operator_session_id,
        "owner_kind": str(durable_owner.get("kind") or "user"),
        "owner_principal_id": str(durable_owner.get("principal_id") or owner_principal_id),
        "service_id": durable_owner.get("service_id"),
        "approval_id": req.approval_id,
        "authority_digest": current.get("authority_digest"),
        "goal_id": current.get("goal_id"),
        "goal_revision": current.get("goal_revision"),
        "plan_revision": current.get("plan_revision"),
        "capability_version": current.get("capability_version"),
        "budget_microusd": 0,
        "budget_digest": current.get("budget_digest"),
        "expires_at": expires_at,
        "request_idempotency_key": req.idempotency_key,
    }
    # #1328: the legacy repair resume consumes its approval only while the seam is
    # active; the WorkBoard dispatch that runs it decides the seam again.
    _require_repository_capability_http()
    try:
        resumed = await durable_job_repository.resume_approved_job(
            safe_job_id,
            approval_receipt=receipt,
            approval_id=req.approval_id,
            authority_digest=str(current.get("authority_digest") or ""),
            goal_id=current.get("goal_id"),
            goal_revision=current.get("goal_revision"),
            plan_revision=current.get("plan_revision"),
            capability_version=str(current.get("capability_version") or ""),
            owner_kind=str(durable_owner.get("kind") or "user"),
            owner_principal_id=str(durable_owner.get("principal_id") or owner_principal_id),
            service_id=durable_owner.get("service_id"),
            budget_microusd=0,
            budget_digest=str(current.get("budget_digest") or ""),
            operator_principal_id=owner_principal_id,
            operator_session_id=operator_session_id,
            expires_at=expires_at,
            expected_revision=current.get("revision"),
        )
    except (DurableJobError, DurableJobTransitionError, ValueError) as exc:
        raise HTTPException(status_code=409, detail={"code": "approval_resume_blocked", "reason": str(exc)[:256], "operator_visible": True}) from exc

    async with get_session() as db:
        persisted = await db.get(RepoRepairProposalRow, req.proposal_id)
        if persisted is None or persisted.owner_principal_id != owner_principal_id or persisted.owner_session_id != operator_session_id:
            raise HTTPException(status_code=409, detail={"code": "repair_proposal_binding_changed"})
        if int(persisted.revision) != int(req.expected_proposal_revision):
            raise HTTPException(status_code=409, detail={"code": "repair_proposal_revision_stale"})
        if persisted.status == "awaiting_approval":
            persisted.status = "approved"
            persisted.revision = int(persisted.revision) + 1
            await db.flush()

    try:
        await _resume_repo_repair_board_attempt(safe_job_id, operator)
    except BoardError as exc:
        raise HTTPException(status_code=503, detail={"code": "repair_board_resume_required", "recovery_action": "retry_same_resume", "operator_visible": True}) from exc
    latest = await durable_job_repository.get_job(safe_job_id) or resumed
    packet, consent, proposal = await _repo_repair_rows(safe_job_id, operator)
    return await _safe_repo_repair_projection(
        safe_job_id,
        latest,
        operator=operator,
        packet=packet,
        consent=consent,
        proposal=proposal,
    )



@router.get("/workflows/repo-repair/{job_id}")
async def get_repo_repair(job_id: str, request: Request):
    operator = _require_authenticated_capability_operator(request)
    safe_job_id, job = await _owned_repo_repair_job(job_id, operator)
    try:
        source_root = await _repo_repair_source_root(safe_job_id, operator)
    except HTTPException:
        raise
    except Exception as exc:
        raise _repo_repair_error(exc) from exc
    if source_root:
        from src.workflows.repo_repair_source import repository_operator_projection
        from src.workflows.repo_repair_source_recovery import RepositorySourceRecoveryError

        _tasks, source, jobs = _repo_repair_source_owner()
        try:
            owner = WorkBoardOwner(principal_id=str(operator.principal.principal_id),
                session_id=str(operator.session_id))
            projection = await repository_operator_projection(
                source, jobs, job_id=safe_job_id,
                owner=owner,
            )
            return await _repo_repair_public_recovery_projection(_tasks, source, jobs,
                job_id=safe_job_id, owner=owner, projection=projection)
        except RepositorySourceRecoveryError as exc:
            raise HTTPException(status_code=exc.status_code, detail={
                "code": exc.code, "operator_visible": True, "no_learning": True,
            }) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise _repo_repair_error(exc) from exc
    packet, consent, proposal = await _repo_repair_rows(safe_job_id, operator)
    return await _safe_repo_repair_projection(
        safe_job_id,
        job,
        operator=operator,
        packet=packet,
        consent=consent,
        proposal=proposal,
    )



@router.post("/workflows/repo-change/preview")
async def preview_repo_change(req: RepoChangePreviewRequest, request: Request):
    operator = _require_authenticated_capability_operator(request)
    return await _preview_repo_change_for_operator(req, operator)



@router.get("/workflows/repo-change/{job_id}")
async def get_repo_change(job_id: str, request: Request):
    operator = _require_authenticated_capability_operator(request)
    job = await durable_job_repository.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "repo_change_job_not_found"})
    if str(job.get("owner", {}).get("principal_id") or "") != str(operator.principal.principal_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_owner_mismatch"})
    if str((job.get("declared_authority") or {}).get("session_id") or "") != str(operator.session_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_session_mismatch"})
    status = str(job.get("status") or "")
    operator_action = (
        "recover_or_cancel" if status in {"running", "unknown_external_effect"}
        else "resume_or_preview" if status in {"accepted", "queued"}
        else "retry_or_cancel" if status in {"failed", "blocked"}
        else "none"
    )
    return {"status": status, "job": job, "operator_action": operator_action}



@router.post("/workflows/repo-change/{job_id}/resume")
async def resume_repo_change(job_id: str, req: RepoChangeResumeRequest, request: Request):
    operator = _require_authenticated_capability_operator(request)
    job = await durable_job_repository.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "repo_change_job_not_found"})
    if str(job.get("owner", {}).get("principal_id") or "") != str(operator.principal.principal_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_owner_mismatch"})
    if str((job.get("declared_authority") or {}).get("session_id") or "") != str(operator.session_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_session_mismatch"})
    return await _run_repo_change_after_approval(job=job, operator=operator, approval_id=req.approval_id)



@router.post("/workflows/repo-change/{job_id}/retry")
async def retry_repo_change(job_id: str, req: RepoChangeRetryRequest, request: Request):
    """Require a fresh preview and approval instead of replaying this job."""

    operator = _require_authenticated_capability_operator(request)
    job = await durable_job_repository.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "repo_change_job_not_found"})
    principal_id = str(operator.principal.principal_id)
    owner = job.get("owner") if isinstance(job.get("owner"), dict) else {}
    if str(owner.get("principal_id") or "") != principal_id:
        raise HTTPException(status_code=403, detail={"code": "repo_change_owner_mismatch"})
    if str((job.get("declared_authority") or {}).get("session_id") or "") != str(operator.session_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_session_mismatch"})
    try:
        canonical_receipt, receipt_digest = _canonical_reconciliation_receipt(req.reconciliation_receipt)
        reconciliation_receipt = json.loads(canonical_receipt)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "repo_change_reconciliation_receipt_invalid", "operator_visible": True},
        ) from exc
    status = str(job.get("status") or "")
    if status in {"unknown_external_effect", "cost_liability", "running"}:
        return {
            "status": status,
            "job": job,
            "operator_action": "reconcile_or_cancel" if status != "running" else "recover_or_cancel",
            "operator_visible": True,
        }
    if status not in {"failed", "blocked"}:
        return {"status": status, "job": job, "operator_action": "none", "operator_visible": True}
    checkpoints = job.get("checkpoints") if isinstance(job.get("checkpoints"), list) else []
    retry_checkpoint = next(
        (
            item
            for item in checkpoints
            if isinstance(item, dict) and item.get("checkpoint_id") == "retry_requires_fresh_approval"
        ),
        None,
    )
    retry_payload = retry_checkpoint.get("payload") if isinstance(retry_checkpoint, dict) else None
    retry_payload = retry_payload if isinstance(retry_payload, dict) else {}
    existing_receipt_digest = retry_payload.get("reconciliation_receipt_digest")
    if existing_receipt_digest is not None and str(existing_receipt_digest) != receipt_digest:
        raise HTTPException(
            status_code=409,
            detail={"code": "repo_change_reconciliation_receipt_conflict", "operator_visible": True},
        )
    already_recorded = existing_receipt_digest == receipt_digest
    if not already_recorded:
        try:
            job = await durable_job_repository.record_recovery_checkpoint(
                job_id,
                owner_kind=str(owner.get("kind") or "user"),
                owner_principal_id=principal_id,
                checkpoint_id="retry_requires_fresh_approval",
                state={
                    "phase": "retry_requires_fresh_approval",
                    "fresh_preview_required": True,
                    "fresh_approval_required": True,
                    "prior_attempt_count": int(job.get("attempt_count") or 0),
                    "reconciliation_receipt_digest": receipt_digest,
                },
                checkpoint_payload={
                    "route": "repo_change_retry",
                    "reason_code": "retry_requires_fresh_approval",
                    "fresh_preview_required": True,
                    "fresh_approval_required": True,
                    "reconciliation_receipt": reconciliation_receipt,
                    "reconciliation_receipt_digest": receipt_digest,
                },
                expected_revision=job.get("revision"),
            )
        except (DurableJobError, ValueError) as exc:
            latest = await durable_job_repository.get_job(job_id)
            latest_checkpoint = next(
                (
                    item
                    for item in (latest.get("checkpoints") or [])
                    if isinstance(item, dict) and item.get("checkpoint_id") == "retry_requires_fresh_approval"
                ),
                None,
            ) if latest is not None else None
            latest_payload = latest_checkpoint.get("payload") if isinstance(latest_checkpoint, dict) else None
            latest_payload = latest_payload if isinstance(latest_payload, dict) else {}
            if latest is not None and latest_payload.get("reconciliation_receipt_digest") == receipt_digest:
                job = latest
            else:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "repo_change_reconciliation_receipt_conflict", "operator_visible": True},
                ) from exc
    return {
        "status": "blocked",
        "durable_status": str(job.get("status") or status),
        "job": job,
        "reason_code": "retry_requires_fresh_approval",
        "operator_action": "create_fresh_preview_and_approval",
        "operator_visible": True,
        "reconciliation_receipt_digest": receipt_digest,
        "learning": "no_learning",
    }



@router.post("/workflows/repo-change/{job_id}/cancel")
async def cancel_repo_change(job_id: str, req: RepoChangeCancelRequest, request: Request):
    operator = _require_authenticated_capability_operator(request)
    return await cancel_repo_change_for_authenticated_operator(
        job_id,
        operator=operator,
        reason=req.reason,
    )



@router.post("/workflows/repo-change/{job_id}/recover")
async def recover_repo_change(job_id: str, request: Request):
    """Recover one expired repository worker through its durable identity."""

    operator = _require_authenticated_capability_operator(request)
    job = await durable_job_repository.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail={"code": "repo_change_job_not_found"})
    if str(job.get("owner", {}).get("principal_id") or "") != str(operator.principal.principal_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_owner_mismatch"})
    if str((job.get("declared_authority") or {}).get("session_id") or "") != str(operator.session_id):
        raise HTTPException(status_code=403, detail={"code": "repo_change_session_mismatch"})
    return await _recover_repo_change_after_restart(job=job, operator=operator)



@router.get("/workflows/jobs/{job_id}")
@router.get("/jobs/{job_id}")
async def get_board_bound_workflow_job(
    job_id: str,
    request: Request,
    include_browser_result: bool = Query(False),
    include_calendar_result: bool = Query(False),
):
    """Return a safe durable-run projection for an owned board attempt.

    Generic workflow reads intentionally remain separate. This route first
    proves that the requested run is the parent of an attempt owned by the
    authenticated operator, then permits only that run's durable descendants.
    Raw arguments, private results, and unbounded runtime prose never cross
    this board readback boundary.
    """

    operator = _require_authenticated_capability_operator(request)
    requested = _safe_board_job_reference(job_id)
    if requested is None:
        raise HTTPException(status_code=404, detail={"code": "workflow_job_not_found"})
    principal_id = str(operator.principal.principal_id)
    session_id = str(operator.session_id)
    async with get_session() as db:
        root_rows = (
            await db.execute(
                select(WorkBoardAttempt.workflow_run_id)
                .join(WorkBoardTask, WorkBoardTask.task_id == WorkBoardAttempt.task_id)
                .where(
                    WorkBoardTask.owner_principal_id == principal_id,
                    WorkBoardTask.owner_session_id == session_id,
                    WorkBoardAttempt.workflow_run_id.is_not(None),
                )
                .limit(257)
            )
        ).scalars().all()
        if len(root_rows) > 256:
            raise HTTPException(status_code=404, detail={"code": "workflow_job_not_found"})
        root_candidates = {str(value) for value in root_rows if value}
        root_records = []
        if root_candidates:
            root_records = (
                await db.execute(
                    select(WorkflowRunState)
                    .where(WorkflowRunState.run_identity.in_(root_candidates))
                    .limit(257)
                )
            ).scalars().all()
        if len(root_records) > 256:
            raise HTTPException(status_code=404, detail={"code": "workflow_job_not_found"})

        def lineage_is_consistent(row: WorkflowRunState) -> bool:
            parent_job_id = str(getattr(row, "parent_job_id", None) or "").strip()
            parent_run_identity = str(getattr(row, "parent_run_identity", None) or "").strip()
            return not (parent_job_id and parent_run_identity and parent_job_id != parent_run_identity)

        # A task attempt is an authorization root only when its durable row
        # exists, is a true root, and does not carry contradictory lineage.
        owned_attempt_roots = {
            str(row.run_identity)
            for row in root_records
            if str(getattr(row, "root_run_identity", None) or "").strip() == str(row.run_identity)
            and str(getattr(row, "operator_session_id", None) or "").strip() == session_id
            and lineage_is_consistent(row)
        }
        allowed = set(owned_attempt_roots)
        if requested not in allowed:
            frontier = list(allowed)
            # Descendant traversal is bounded; a malformed lineage cannot
            # turn an operator read into an unbounded database scan.
            for _ in range(32):
                if not frontier or len(allowed) >= 256:
                    break
                descendants = (
                    await db.execute(
                        select(WorkflowRunState.run_identity).where(
                            or_(
                                WorkflowRunState.parent_job_id.in_(frontier),
                                WorkflowRunState.parent_run_identity.in_(frontier),
                            ),
                            # Every descendant must retain the exact durable
                            # root that was proven against the current
                            # operator's owned task attempt.  A parent pointer
                            # alone cannot authorize a row whose root is
                            # missing or belongs to another tree.
                            WorkflowRunState.root_run_identity.in_(owned_attempt_roots),
                            # If both durable parent columns are present they
                            # must identify the same parent.  A contradictory
                            # pair is not a usable lineage proof.
                            or_(
                                WorkflowRunState.parent_job_id.is_(None),
                                WorkflowRunState.parent_run_identity.is_(None),
                                WorkflowRunState.parent_job_id == WorkflowRunState.parent_run_identity,
                            ),
                            # An explicitly foreign operator session cannot
                            # become a trusted bridge to a later NULL-session
                            # descendant.  Only current-session or unbound
                            # adapter rows may extend the owned lineage.
                            or_(
                                WorkflowRunState.operator_session_id.is_(None),
                                WorkflowRunState.operator_session_id == session_id,
                            ),
                        )
                        .limit(257)
                    )
                ).scalars().all()
                if len(descendants) > 256:
                    raise HTTPException(status_code=404, detail={"code": "workflow_job_not_found"})
                next_frontier = _bounded_lineage_expansion(allowed, descendants)
                if next_frontier is None:
                    raise HTTPException(status_code=404, detail={"code": "workflow_job_not_found"})
                allowed.update(next_frontier)
                frontier = next_frontier
            if requested not in allowed:
                raise HTTPException(status_code=404, detail={"code": "workflow_job_not_found"})
        run = (
            await db.execute(
                select(WorkflowRunState).where(WorkflowRunState.run_identity == requested)
            )
        ).scalar_one_or_none()
        if run is None:
            raise HTTPException(status_code=404, detail={"code": "workflow_job_not_found"})
        bound_session = str(getattr(run, "operator_session_id", None) or "").strip()
        # Board wrapper roots carry the authenticated operator session.  The
        # governed child adapter can omit that field while retaining its
        # validated parent_job_id; the bounded traversal above proves that
        # such a child belongs to the current operator's board attempt tree.
        # An explicit session on any descendant must still match exactly.
        is_proven_descendant = requested not in owned_attempt_roots and requested in allowed
        if bound_session and bound_session != session_id:
            raise HTTPException(status_code=404, detail={"code": "workflow_job_not_found"})
        if not bound_session and not is_proven_descendant:
            raise HTTPException(status_code=404, detail={"code": "workflow_job_not_found"})
        projected = _safe_board_job_projection(run)
        if include_browser_result or include_calendar_result:
            task_attempt = (
                await db.execute(
                    select(WorkBoardTask, WorkBoardAttempt)
                    .join(WorkBoardAttempt, WorkBoardAttempt.task_id == WorkBoardTask.task_id)
                    .where(
                        WorkBoardAttempt.workflow_run_id == requested,
                        WorkBoardTask.owner_principal_id == principal_id,
                        WorkBoardTask.owner_session_id == session_id,
                    )
                    .limit(2)
                )
            ).first()
            preview_task: WorkBoardTask | None = None
            preview_attempt: WorkBoardAttempt | None = None
            preview_goal: Goal | None = None
            if task_attempt is not None:
                preview_task, preview_attempt = task_attempt
                preview_goal = (
                    await db.execute(
                        select(Goal).where(
                            Goal.id == preview_task.goal_id,
                            Goal.owner_principal_id == principal_id,
                            Goal.owner_session_id == session_id,
                        )
                    )
                ).scalar_one_or_none()
            if include_browser_result:
                browser_result = _browser_preview_projection(
                    run,
                    task=preview_task,
                    attempt=preview_attempt,
                    goal=preview_goal,
                )
                projected["browser_result_status"] = (
                    "available" if browser_result is not None else _BROWSER_PREVIEW_STATUS_UNAVAILABLE
                )
                projected["browser_result"] = browser_result
            if include_calendar_result:
                calendar_result = await _calendar_result_projection(
                    run,
                    db=db,
                    task=preview_task,
                    attempt=preview_attempt,
                    goal=preview_goal,
                )
                projected["calendar_result_status"] = (
                    "available" if calendar_result is not None else _CALENDAR_RESULT_STATUS_UNAVAILABLE
                )
                projected["calendar_result"] = calendar_result
        return {"job": projected}



@router.get("/workflows")
async def list_workflows():
    base_tools, active_skill_names, mcp_mode = get_base_tools_and_active_skills()
    workflows = []
    for workflow in workflow_manager.list_workflows(
        available_tool_names=[tool.name for tool in base_tools],
        active_skill_names=active_skill_names,
    ):
        boundaries = workflow.get("execution_boundaries", [])
        risk_level = workflow.get("risk_level", "low")
        requires_approval = (
            risk_level == "high"
            or ("external_mcp" in boundaries and mcp_mode == "approval")
        )
        if "external_mcp" in boundaries and mcp_mode == "approval":
            approval_behavior = "always"
        elif risk_level == "high":
            approval_behavior = "high_risk_mode"
        else:
            approval_behavior = "never"
        workflows.append({
            **workflow,
            "requires_approval": requires_approval,
            "approval_behavior": approval_behavior,
        })
    return {"workflows": workflows}



@router.get("/workflows/diagnostics")
async def workflow_diagnostics():
    diagnostics = workflow_manager.get_diagnostics()
    return diagnostics



@router.get("/workflows/runtimes")
async def list_workflow_runtimes():
    snapshot = _workflow_extension_snapshot()
    inventory = list_workflow_runtime_inventory(snapshot.list_contributions("workflow_runtimes"))
    return {
        "runtimes": [
            {
                "extension_id": item.extension_id,
                "name": item.name,
                "engine_kind": item.engine_kind,
                "description": item.description,
                "delegation_mode": item.delegation_mode,
                "checkpoint_policy": item.checkpoint_policy,
                "structured_output": item.structured_output,
                "default_output_surface": item.default_output_surface,
                "reference": item.reference,
            }
            for item in inventory
        ]
    }



@router.get("/workflows/{name}/source")
async def get_workflow_source(name: str):
    workflow = workflow_manager.get_workflow(name)
    if workflow is None or not workflow.file_path:
        raise HTTPException(status_code=404, detail=f"Workflow '{name}' not found")
    try:
        with open(workflow.file_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to read workflow source: {exc}") from exc
    validation = _validate_workflow_content(content, path=workflow.file_path)
    return {
        "name": name,
        "file_path": workflow.file_path,
        "content": content,
        **validation,
    }



@router.post("/workflows/validate")
async def validate_workflow_draft(req: WorkflowDraftRequest):
    return _validate_workflow_content(req.content, path=req.file_name or "<draft>")



@router.post("/workflows/save")
async def save_workflow_draft(req: WorkflowDraftRequest, request: Request):
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    revocation_scope = None
    try:
        revocation_scope = _begin_rest_revocation_watch(request)
        await _workflow_session_fence(request, revocation_scope)
        validation = _validate_workflow_content(req.content, path=req.file_name or "<draft>")
        if not bool(validation["valid"]) or not isinstance(validation["workflow"], dict):
            raise HTTPException(status_code=400, detail={"message": "Workflow draft is invalid", **validation})
        file_name = _resolve_workflow_file_name(
            req.file_name,
            default_name=_safe_markdown_filename(str(validation["workflow"]["name"])),
        )
        _ensure_workflow_manager_workspace_extensions_loaded()
        await _workflow_session_fence(request, revocation_scope)
        target_path = str(save_workspace_contribution("workflows", file_name=file_name, content=req.content))
        workflows = workflow_manager.reload()
        await _workflow_session_fence(request, revocation_scope)
        await log_integration_event(
            integration_type="workflow",
            name=str(validation["workflow"]["name"]),
            outcome="succeeded",
            details={
                "saved_path": target_path,
                "validation": validation,
            },
        )
        await _workflow_session_fence(request, revocation_scope)
        return {
            "status": "saved",
            "file_path": target_path,
            "workflows": workflows,
            **_validate_workflow_content(req.content, path=target_path),
        }
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked during workflow save."},
        ) from exc
    finally:
        await _end_rest_revocation_watch(revocation_scope)
        reset_runtime_context(tokens)



@router.put("/workflows/{name}")
async def update_workflow(name: str, req: UpdateWorkflowRequest, request: Request):
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    revocation_scope = None
    try:
        revocation_scope = _begin_rest_revocation_watch(request)
        await _workflow_session_fence(request, revocation_scope)
        ok = workflow_manager.enable(name) if req.enabled else workflow_manager.disable(name)
        if not ok:
            await _workflow_session_fence(request, revocation_scope)
            await log_integration_event(
                integration_type="workflow",
                name=_safe_workflow_token(name, fallback="workflow"),
                outcome="failed",
                details={
                    "status": "not_found",
                    "enabled": req.enabled,
                },
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=404, detail="workflow_not_found")
        await _workflow_session_fence(request, revocation_scope)
        await log_integration_event(
            integration_type="workflow",
            name=_safe_workflow_token(name, fallback="workflow"),
            outcome="succeeded",
            details={"enabled": req.enabled},
        )
        await _workflow_session_fence(request, revocation_scope)
        return {"status": "updated", "name": name, "enabled": req.enabled}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked during workflow update."},
        ) from exc
    finally:
        await _end_rest_revocation_watch(revocation_scope)
        reset_runtime_context(tokens)



@router.post("/workflows/reload")
async def reload_workflows(request: Request):
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    revocation_scope = None
    try:
        revocation_scope = _begin_rest_revocation_watch(request)
        await _workflow_session_fence(request, revocation_scope)
        workflows = workflow_manager.reload()
        await _workflow_session_fence(request, revocation_scope)
        await log_integration_event(
            integration_type="workflows",
            name="reload",
            outcome="succeeded",
            details={
                "count": len(workflows),
                "enabled_count": sum(1 for workflow in workflows if workflow.get("enabled", False)),
                "workflow_names": [workflow["name"] for workflow in workflows],
            },
        )
        await _workflow_session_fence(request, revocation_scope)
        return {"status": "reloaded", "count": len(workflows), "workflows": workflows}
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked during workflow reload."},
        ) from exc
    finally:
        await _end_rest_revocation_watch(revocation_scope)
        reset_runtime_context(tokens)



@router.get("/workflows/runs")
async def list_workflow_runs(
    request: Request,
    limit: int = Query(default=12, ge=1, le=50),
    session_id: str | None = Query(default=None),
):
    operator = _require_authenticated_capability_operator(request)
    runs = await _list_workflow_runs(limit=limit, session_id=session_id)
    # Audit projections can predate durable ownership.  They are deliberately
    # omitted from this authenticated surface rather than being exposed under
    # a caller-selected conversation session.
    visible_runs = [
        run
        for run in runs
        if _workflow_owner_is_bound(run, operator.principal.principal_id)
    ]
    return {
        "runs": [
            projection
            for run in visible_runs
            if (projection := _safe_workflow_run_projection(run)) is not None
        ]
    }



@router.post("/workflows/runs/{run_identity:path}/resume-plan")
async def build_workflow_resume_plan(
    run_identity: str,
    request: Request,
    req: WorkflowResumePlanRequest | None = None,
):
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    revocation_scope = None
    try:
        revocation_scope = _begin_rest_revocation_watch(request)
        await _workflow_session_fence(request, revocation_scope)
        try:
            run = await _find_workflow_run_for_control(run_identity)
        except HTTPException as exc:
            safe_detail = "workflow_run_not_found" if exc.status_code == 404 else _safe_workflow_http_detail(exc.status_code)
            await _record_workflow_route_receipt(
                event_type="workflow_resume_plan_refused",
                session_id=active_session_id,
                run_identity=run_identity,
                action="resume",
                status_code=exc.status_code,
                detail=safe_detail,
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=exc.status_code, detail=safe_detail) from exc
        await _workflow_session_fence(request, revocation_scope)
        if run is None:
            detail = "workflow_run_not_found"
            await _record_workflow_route_receipt(
                event_type="workflow_resume_plan_refused",
                session_id=active_session_id,
                run_identity=run_identity,
                action="resume",
                status_code=404,
                detail=detail,
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=404, detail=detail)
        if not _workflow_owner_is_bound(run, operator.principal.principal_id):
            detail = "workflow_owner_mismatch"
            await _record_workflow_route_receipt(
                event_type="workflow_resume_plan_refused",
                session_id=active_session_id,
                run_identity=run_identity,
                action="resume",
                status_code=403,
                detail=detail,
                workflow_name=run.get("workflow_name"),
                step_id=req.step_id if req is not None else None,
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=403, detail=detail)
        identity_detail = _workflow_recovery_identity_detail(
            run=run,
            run_identity=run_identity,
            operator_session_id=active_session_id,
        )
        if identity_detail is not None:
            detail = identity_detail
            await _record_workflow_route_receipt(
                event_type="workflow_resume_plan_refused",
                session_id=active_session_id,
                run_identity=run_identity,
                action="resume",
                status_code=403,
                detail=detail,
                workflow_name=run.get("workflow_name"),
                step_id=req.step_id if req is not None else None,
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=403, detail=detail)
        if _is_typed_workflow_run(run):
            # Refresh the typed row so a stale list projection cannot produce
            # a resume draft with an old revision, lease, or parent fence.
            try:
                run = await _load_typed_workflow_run_for_control(
                    run_identity,
                    principal_id=operator.principal.principal_id,
                    session_id=active_session_id,
                )
            except HTTPException as exc:
                detail = str(exc.detail or "workflow_owner_mismatch")
                await _record_workflow_route_receipt(
                    event_type="workflow_resume_plan_refused",
                    session_id=active_session_id,
                    run_identity=run_identity,
                    action="resume",
                    status_code=exc.status_code,
                    detail=detail,
                    workflow_name=run.get("workflow_name") if isinstance(run, dict) else None,
                )
                await _workflow_session_fence(request, revocation_scope)
                raise
            if run is None:
                detail = "workflow_run_not_found"
                await _workflow_session_fence(request, revocation_scope)
                raise HTTPException(status_code=404, detail=detail)
            identity_detail = _workflow_identity_binding_detail(
                run=run,
                run_identity=run_identity,
                operator_context=req.operator_context if req is not None else None,
                require_plan_revision=True,
            )
            if identity_detail is not None:
                await _record_workflow_route_receipt(
                    event_type="workflow_resume_plan_refused",
                    session_id=active_session_id,
                    run_identity=run_identity,
                    action="resume",
                    status_code=409,
                    detail=identity_detail,
                    workflow_name=run.get("workflow_name"),
                    step_id=req.step_id if req is not None else None,
                )
                await _workflow_session_fence(request, revocation_scope)
                raise HTTPException(status_code=409, detail=identity_detail)
            goal_detail = await _workflow_current_goal_binding_detail(run)
            if goal_detail is not None:
                await _record_workflow_route_receipt(
                    event_type="workflow_resume_plan_refused",
                    session_id=active_session_id,
                    run_identity=run_identity,
                    action="resume",
                    status_code=409,
                    detail=goal_detail,
                    workflow_name=run.get("workflow_name"),
                    step_id=req.step_id if req is not None else None,
                )
                await _workflow_session_fence(request, revocation_scope)
                raise HTTPException(status_code=409, detail=goal_detail)
            typed_lease = run.get("lease") if isinstance(run.get("lease"), dict) else {}
            typed_lease_owner = str(typed_lease.get("owner") or "").strip()
            if typed_lease_owner and typed_lease_owner != _workflow_canonical_lease_owner(run_identity):
                detail = "workflow_control_lease_blocked"
                await _record_workflow_route_receipt(
                    event_type="workflow_resume_plan_refused",
                    session_id=active_session_id,
                    run_identity=run_identity,
                    action="resume",
                    status_code=423,
                    detail=detail,
                    workflow_name=run.get("workflow_name"),
                )
                await _workflow_session_fence(request, revocation_scope)
                raise HTTPException(status_code=423, detail=detail)
        else:
            identity_detail = _workflow_identity_binding_detail(
                run=run,
                run_identity=run_identity,
                operator_context=req.operator_context if req is not None else None,
                require_plan_revision=True,
            )
            if identity_detail is not None:
                await _record_workflow_route_receipt(
                    event_type="workflow_resume_plan_refused",
                    session_id=active_session_id,
                    run_identity=run_identity,
                    action="resume",
                    status_code=409,
                    detail=identity_detail,
                    workflow_name=run.get("workflow_name"),
                    step_id=req.step_id if req is not None else None,
                )
                await _workflow_session_fence(request, revocation_scope)
                raise HTTPException(status_code=409, detail=identity_detail)
            goal_detail = await _workflow_current_goal_binding_detail(run)
            if goal_detail is not None:
                await _record_workflow_route_receipt(
                    event_type="workflow_resume_plan_refused",
                    session_id=active_session_id,
                    run_identity=run_identity,
                    action="resume",
                    status_code=409,
                    detail=goal_detail,
                    workflow_name=run.get("workflow_name"),
                    step_id=req.step_id if req is not None else None,
                )
                await _workflow_session_fence(request, revocation_scope)
                raise HTTPException(status_code=409, detail=goal_detail)
        replay_block_reason = str(run.get("replay_block_reason") or "").strip() or None
        if replay_block_reason or run.get("replay_allowed") is False:
            detail = _workflow_replay_block_detail(replay_block_reason)
            await _record_workflow_route_receipt(
                event_type="workflow_resume_plan_refused",
                session_id=active_session_id,
                run_identity=run_identity,
                action="resume",
                status_code=409,
                detail=detail,
                workflow_name=run.get("workflow_name"),
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=409, detail=detail)
        requested_step_id = _workflow_requested_step_id(
            run,
            req.step_id if req is not None else None,
        )
        try:
            resume_plan = _workflow_resume_plan(
                run,
                approvals=list(run.get("pending_approvals", [])),
                requested_step_id=requested_step_id,
            )
        except HTTPException as exc:
            if exc.status_code == 404:
                detail = "workflow_checkpoint_not_found"
            elif exc.status_code == 409:
                raw_detail = str(exc.detail or "")
                detail = (
                    "Workflow run must clear the approval gate before branching from a later checkpoint"
                    if "approval gate" in raw_detail.lower()
                    else "Workflow checkpoint cannot be reused because the parent run did not persist reusable checkpoint state"
                )
            else:
                detail = _safe_workflow_http_detail(exc.status_code, fallback="workflow_resume_plan_refused")
            audit_detail = _safe_workflow_http_detail(
                exc.status_code,
                fallback="workflow_resume_plan_refused",
            )
            await _record_workflow_route_receipt(
                event_type="workflow_resume_plan_refused",
                session_id=active_session_id,
                run_identity=run_identity,
                action="resume",
                status_code=exc.status_code,
                detail=audit_detail,
                workflow_name=run.get("workflow_name"),
                step_id=req.step_id if req is not None else None,
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=exc.status_code, detail=detail) from exc
        except Exception as exc:
            try:
                await _record_workflow_route_receipt(
                    event_type="workflow_resume_plan_failed",
                    session_id=active_session_id,
                    run_identity=run_identity,
                    action="resume",
                    status_code=500,
                    detail="workflow_resume_plan_refused",
                    workflow_name=run.get("workflow_name"),
                    step_id=req.step_id if req is not None else None,
                )
            except Exception:
                # The durable receipt is best effort at this boundary; never
                # replace the safe refusal with an audit/storage exception.
                logger.exception("Workflow resume-plan failure receipt could not be persisted")
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=500, detail="workflow_resume_plan_refused") from exc
        await _workflow_session_fence(request, revocation_scope)
        safe_plan = _safe_workflow_resume_plan(resume_plan)
        return {
            "run_identity": _safe_workflow_identity(run_identity),
            "workflow_name": _safe_workflow_token(run.get("workflow_name"), fallback="workflow"),
            "resume_plan": safe_plan,
        }
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked during workflow resume planning."},
        ) from exc
    finally:
        await _end_rest_revocation_watch(revocation_scope)
        reset_runtime_context(tokens)



@router.post("/workflows/runs/{run_identity:path}/control")
async def control_workflow_run(
    run_identity: str,
    req: WorkflowRunControlRequest,
    request: Request,
):
    operator = _require_authenticated_capability_operator(request)
    active_session_id = operator.session_id
    tokens = set_runtime_context(
        active_session_id,
        context_manager.get_context().approval_mode,
        trust_principal=bind_operator_principal(operator, active_session_id),
    )
    revocation_scope = None
    action = ""
    run: dict[str, Any] | None = None
    try:
        revocation_scope = _begin_rest_revocation_watch(request)
        await _workflow_session_fence(request, revocation_scope)
        action = req.action.strip().lower().replace("-", "_")
        if action not in _WORKFLOW_CONTROL_ACTIONS:
            detail = "workflow_control_action_unsupported"
            await _record_workflow_route_receipt(
                event_type="workflow_control_refused",
                session_id=active_session_id,
                run_identity=run_identity,
                action=action,
                status_code=422,
                detail=detail,
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=422, detail=detail)

        try:
            run = await _find_workflow_run_for_control(run_identity)
        except HTTPException as exc:
            safe_detail = "workflow_run_not_found" if exc.status_code == 404 else _safe_workflow_http_detail(exc.status_code)
            await _record_workflow_route_receipt(
                event_type="workflow_control_refused",
                session_id=active_session_id,
                run_identity=run_identity,
                action=action,
                status_code=exc.status_code,
                detail=safe_detail,
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=exc.status_code, detail=safe_detail) from exc
        await _workflow_session_fence(request, revocation_scope)
        if run is None:
            detail = "workflow_run_not_found"
            await _record_workflow_route_receipt(
                event_type="workflow_control_refused",
                session_id=active_session_id,
                run_identity=run_identity,
                action=action,
                status_code=404,
                detail=detail,
            )
            await _workflow_session_fence(request, revocation_scope)
            raise HTTPException(status_code=404, detail=detail)

        # A repository double or a direct typed read may provide the nested
        # schema-v2 owner/lease shape.  Normalize it before the ingress owner
        # check so every route decision uses the same canonical projection.
        if _is_typed_workflow_run(run):
            run = _canonical_workflow_projection_input(run) or run

        recovery_session_id = str(run.get("session_id") or "").strip() or None
        # A route auth session is the ingress fence.  Parent checkpoint
        # authority is fenced to the run's conversation session so the draft
        # can be consumed by WorkflowTool under that same session.
        owner = _workflow_operator_owner(
            operator.principal.principal_id,
            recovery_session_id or active_session_id,
        )
        target = str(req.target or req.step_id or run.get("workflow_name") or run_identity).strip()
        requested_step_id = _workflow_requested_step_id(run, req.step_id)
        safe_step_id = _safe_workflow_step_id(requested_step_id) if requested_step_id else None
        operator_context = {
            **(req.operator_context or {}),
            "workflow_name": run.get("workflow_name"),
            "thread_id": run.get("thread_id"),
            "session_id": run.get("session_id"),
            "operator_session_id": active_session_id,
            "recovery_session_id": recovery_session_id,
            "operator_principal_id": operator.principal.principal_id,
            "requested_owner": req.owner,
            "requested_step_id": safe_step_id,
        }

        lease_result = None
        recovery_result = None
        transition_result = None
        resume_plan = None

        async def log_refusal(
            *,
            status_code: int,
            detail: str,
            lease: dict[str, Any] | None = None,
            recovery: dict[str, Any] | None = None,
            transition: dict[str, Any] | None = None,
        ) -> None:
            assert_runtime_not_revoked()
            safe_target = _safe_operator_recovery_target(target)
            await audit_repository.log_event(
                session_id=run.get("session_id") if isinstance(run.get("session_id"), str) else None,
                actor="operator",
                event_type="workflow_control_refused",
                tool_name=_safe_workflow_token(run.get("tool_name"), fallback="workflow"),
                risk_level=str(run.get("risk_level") or "medium"),
                policy_mode=get_current_tool_policy_mode(),
                summary="Workflow operator control refused",
                details={
                    "run_identity_digest": _workflow_identity_digest(run_identity),
                    "workflow_name": _safe_workflow_token(run.get("workflow_name"), fallback="workflow"),
                    "action": _safe_workflow_action(action),
                    "target": safe_target["target"],
                    "target_digest": safe_target["target_digest"],
                    "step_id": safe_step_id,
                    "action_handle_digest": (
                        _workflow_identity_digest(
                            json.dumps(req.action_handle, sort_keys=True, separators=(",", ":"))
                        )
                        if req.action_handle is not None
                        else None
                    ),
                    "status_code": status_code,
                    "detail": _safe_workflow_refusal_detail(detail),
                    "external_action_allowed": False,
                    "lease_receipt": _safe_workflow_receipt(lease.get("receipt"))
                    if isinstance(lease, dict)
                    else None,
                    "recovery_receipt": _safe_workflow_receipt(recovery.get("receipt"))
                    if isinstance(recovery, dict)
                    else None,
                    "transition_receipt": _safe_workflow_receipt(transition.get("receipt"))
                    if isinstance(transition, dict)
                    else None,
                },
            )
            await _workflow_session_fence(request, revocation_scope)

        if (
            action not in _WORKFLOW_INSPECTION_ACTIONS
            and not _workflow_owner_is_bound(run, operator.principal.principal_id)
        ):
            await log_refusal(status_code=403, detail="workflow_owner_mismatch")
            raise HTTPException(status_code=403, detail="workflow_owner_mismatch")

        if action in _WORKFLOW_IDENTITY_BOUND_ACTIONS:
            identity_detail = _workflow_recovery_identity_detail(
                run=run,
                run_identity=run_identity,
                operator_session_id=active_session_id,
            )
            if identity_detail is not None:
                await log_refusal(status_code=403, detail=identity_detail)
                raise HTTPException(status_code=403, detail=identity_detail)
            identity_detail = _workflow_identity_binding_detail(
                run=run,
                run_identity=run_identity,
                operator_context=req.operator_context,
                require_plan_revision=True,
            )
            if identity_detail is not None:
                await log_refusal(status_code=409, detail=identity_detail)
                raise HTTPException(status_code=409, detail=identity_detail)
            if not _is_typed_workflow_run(run):
                goal_detail = await _workflow_current_goal_binding_detail(run)
                if goal_detail is not None:
                    await log_refusal(status_code=409, detail=goal_detail)
                    raise HTTPException(status_code=409, detail=goal_detail)

        # The cockpit only receives opaque action handles. Resolve the handle
        # against this authenticated run before changing its durable fence;
        # client supplied parent metadata is never authority.
        if req.action_handle is not None:
            try:
                handle_step_id = _validate_workflow_action_handle(
                    req.action_handle,
                    run=run,
                    run_identity=run_identity,
                    action=action,
                )
            except HTTPException as exc:
                detail = str(exc.detail or "workflow_action_handle_invalid")
                await log_refusal(status_code=exc.status_code, detail=detail)
                raise
            explicit_step_id = _workflow_requested_step_id(run, req.step_id)
            if explicit_step_id and handle_step_id and explicit_step_id != handle_step_id:
                detail = "workflow_action_handle_mismatch"
                await log_refusal(status_code=409, detail=detail)
                raise HTTPException(status_code=409, detail=detail)
            if handle_step_id:
                requested_step_id = handle_step_id
                safe_step_id = _safe_workflow_step_id(handle_step_id)
                operator_context["requested_step_id"] = safe_step_id

        if _is_typed_workflow_run(run):
            # Schema-v2 rows are owned by DurableJobRepository.  Route them
            # before the legacy orchestration lease/control calls below; the
            # latter intentionally reject typed rows rather than silently
            # changing a canonical job through a second state machine.
            try:
                typed_result = await _control_typed_workflow_run(
                    run_identity=run_identity,
                    action=action,
                    run=run,
                    principal_id=operator.principal.principal_id,
                    session_id=active_session_id,
                    operator_context=operator_context,
                )
            except HTTPException as exc:
                await log_refusal(
                    status_code=exc.status_code,
                    detail=str(exc.detail or "workflow_control_failed"),
                )
                raise
            await _workflow_session_fence(request, revocation_scope)
            return typed_result

        replay_block_reason = str(run.get("replay_block_reason") or "") or None
        if replay_block_reason in {"approval_context_changed", "approval_context_missing"}:
            await log_refusal(status_code=409, detail=replay_block_reason)
            raise HTTPException(
                status_code=409,
                detail=(
                    "Workflow trust boundary changed; start a fresh run instead of applying a live control."
                    if replay_block_reason == "approval_context_changed"
                    else (
                        "Workflow predates trust-boundary tracking; start a fresh run "
                        "instead of applying a live control."
                    )
                ),
            )

        if action in _WORKFLOW_REPLAY_ACTIONS and not recovery_session_id:
            detail = "workflow_owner_mismatch"
            await log_refusal(status_code=403, detail=detail)
            raise HTTPException(status_code=403, detail=detail)

        if action in _WORKFLOW_REPLAY_ACTIONS and (
            replay_block_reason is not None or run.get("replay_allowed") is False
        ):
            detail = _workflow_replay_block_detail(replay_block_reason)
            await log_refusal(status_code=409, detail=detail)
            raise HTTPException(status_code=409, detail=detail)

        if action in _WORKFLOW_REPLAY_ACTIONS:
            try:
                resume_plan = _workflow_resume_plan(
                    run,
                    approvals=list(run.get("pending_approvals", [])),
                    requested_step_id=requested_step_id,
                )
            except HTTPException as exc:
                if exc.status_code == 404:
                    detail = "workflow_checkpoint_not_found"
                elif exc.status_code == 409:
                    raw_detail = str(exc.detail or "")
                    detail = (
                        "workflow_approval_gate_blocked"
                        if "approval gate" in raw_detail.lower()
                        else "workflow_checkpoint_not_reusable"
                    )
                else:
                    detail = _safe_workflow_http_detail(exc.status_code)
                await log_refusal(status_code=exc.status_code, detail=detail)
                raise HTTPException(status_code=exc.status_code, detail=detail) from exc

            await _workflow_session_fence(request, revocation_scope)
            lease_result = await workflow_state_repository.acquire_or_renew_v2_lease(
                run_identity=run_identity,
                owner=owner,
            )
            await _workflow_session_fence(request, revocation_scope)
            if lease_result is None:
                detail = "workflow_run_not_persisted"
                await log_refusal(status_code=404, detail=detail)
                raise HTTPException(status_code=404, detail=detail)
            lease_receipt = lease_result.get("receipt") if isinstance(lease_result, dict) else None
            if isinstance(lease_receipt, dict) and lease_receipt.get("status") == "blocked":
                detail = _safe_workflow_refusal_detail(
                    lease_receipt.get("blocked_reason"),
                    fallback="workflow_control_lease_blocked",
                )
                await log_refusal(status_code=423, detail=detail, lease=lease_result)
                raise HTTPException(status_code=423, detail=detail)

            # Lease acquisition supplies the parent's current fencing revision
            # for any manual checkpoint draft returned to the operator.
            orchestration = lease_result.get("orchestration_v2") if isinstance(lease_result, dict) else None
            if isinstance(orchestration, dict):
                try:
                    resume_plan = _workflow_resume_plan(
                        {**run, "orchestration_v2": orchestration},
                        approvals=list(run.get("pending_approvals", [])),
                        requested_step_id=requested_step_id,
                    )
                except HTTPException as exc:
                    detail = _safe_workflow_http_detail(exc.status_code)
                    if exc.status_code == 404:
                        detail = "workflow_checkpoint_not_found"
                    elif exc.status_code == 409:
                        detail = "workflow_checkpoint_not_reusable"
                    await log_refusal(
                        status_code=exc.status_code,
                        detail=detail,
                        lease=lease_result,
                    )
                    raise HTTPException(status_code=exc.status_code, detail=detail) from exc
                except Exception as exc:
                    await log_refusal(
                        status_code=500,
                        detail="workflow_control_failed",
                        lease=lease_result,
                    )
                    raise HTTPException(status_code=500, detail="workflow_control_failed") from exc

            await _workflow_session_fence(request, revocation_scope)
            recovery_result = await workflow_state_repository.build_v2_recovery_plan(
                run_identity=run_identity,
                owner=owner,
                approval_context=run.get("current_approval_context") or run.get("approval_context"),
            )
            await _workflow_session_fence(request, revocation_scope)
            if recovery_result is None:
                detail = "workflow_run_not_persisted"
                await log_refusal(
                    status_code=404,
                    detail=detail,
                    lease=lease_result,
                )
                raise HTTPException(status_code=404, detail=detail)
            recovery_receipt = recovery_result.get("receipt") if isinstance(recovery_result, dict) else None
            if isinstance(recovery_receipt, dict) and recovery_receipt.get("status") == "blocked":
                detail = _safe_workflow_refusal_detail(
                    recovery_receipt.get("blocked_reason"),
                    fallback="workflow_recovery_blocked",
                )
                await log_refusal(status_code=409, detail=detail, lease=lease_result, recovery=recovery_result)
                raise HTTPException(status_code=409, detail=detail)

        control_result = None
        if action in _WORKFLOW_REPLAY_ACTIONS:
            await _workflow_session_fence(request, revocation_scope)
            expected_revision = None
            if isinstance(lease_result, dict):
                orchestration = lease_result.get("orchestration_v2")
                if isinstance(orchestration, dict) and orchestration.get("revision") is not None:
                    expected_revision = int(orchestration["revision"])
            transition_result = await workflow_state_repository.record_v2_transition(
                run_identity=run_identity,
                transition_key=f"operator:{action}:{safe_step_id or 'run'}",
                transition_type=action,
                owner=owner,
                # Keep the validated id in the trusted transition ledger;
                # safe projections and audit carry only its digest.
                step_id=requested_step_id,
                expected_revision=expected_revision,
            )
            await _workflow_session_fence(request, revocation_scope)
            if not isinstance(transition_result, dict) or not isinstance(transition_result.get("receipt"), dict):
                detail = "workflow_transition_unavailable"
                await log_refusal(
                    status_code=404,
                    detail=detail,
                    lease=lease_result,
                    recovery=recovery_result,
                    transition=transition_result,
                )
                raise HTTPException(status_code=404, detail=detail)
            transition_receipt = transition_result.get("receipt") if isinstance(transition_result, dict) else None
            if isinstance(transition_receipt, dict) and transition_receipt.get("status") == "blocked":
                detail = _safe_workflow_refusal_detail(
                    transition_receipt.get("blocked_reason"),
                    fallback="workflow_transition_blocked",
                )
                await log_refusal(
                    status_code=409,
                    detail=detail,
                    lease=lease_result,
                    recovery=recovery_result,
                    transition=transition_result,
                )
                raise HTTPException(status_code=409, detail=detail)

        # Persist the enabled control only after a replay transition has been
        # accepted.  A refused/missing transition must not leave an enabled
        # durable control receipt behind.
        await _workflow_session_fence(request, revocation_scope)
        control_result = await workflow_state_repository.record_v2_operator_recovery_control(
            run_identity=run_identity,
            action=action,
            target=target,
            operator_context=operator_context,
            enabled=True,
            owner=owner if action in _WORKFLOW_REPLAY_ACTIONS else None,
            expected_revision=(
                int(transition_result["orchestration_v2"].get("revision"))
                if isinstance(transition_result, dict)
                and isinstance(transition_result.get("orchestration_v2"), dict)
                and transition_result["orchestration_v2"].get("revision") is not None
                else expected_revision if action in _WORKFLOW_REPLAY_ACTIONS else None
            ),
            lease_id=(
                str(
                    _as_record(
                        _as_record(lease_result.get("orchestration_v2") if isinstance(lease_result, dict) else {}).get("lease")
                    ).get("lease_id")
                    or ""
                ).strip()
                or None
            ),
            transition_key=(
                str(transition_result["receipt"].get("transition_key") or "").strip()
                if isinstance(transition_result, dict)
                and isinstance(transition_result.get("receipt"), dict)
                else None
            ),
        )
        await _workflow_session_fence(request, revocation_scope)
        if not isinstance(control_result, dict) or not isinstance(control_result.get("receipt"), dict):
            detail = "workflow_control_state_unavailable"
            await log_refusal(
                status_code=404,
                detail=detail,
                lease=lease_result,
                recovery=recovery_result,
                transition=transition_result,
            )
            raise HTTPException(status_code=404, detail=detail)
        control_receipt = control_result.get("receipt")
        if (
            action in _WORKFLOW_REPLAY_ACTIONS
            and isinstance(control_receipt, dict)
            and control_receipt.get("status") == "blocked"
        ):
            detail = _safe_workflow_refusal_detail(
                control_receipt.get("blocked_reason"),
                fallback="workflow_control_fence_blocked",
            )
            await log_refusal(
                status_code=409,
                detail=detail,
                lease=lease_result,
                recovery=recovery_result,
                transition=transition_result,
            )
            raise HTTPException(status_code=409, detail=detail)

        # The control receipt advances the same fence as the transition.  A
        # draft built before it would carry a stale parent revision, so rebuild
        # from the authoritative post-control orchestration state.
        if action in _WORKFLOW_REPLAY_ACTIONS and isinstance(control_result.get("orchestration_v2"), dict):
            try:
                resume_plan = _workflow_resume_plan(
                    {**run, "orchestration_v2": control_result["orchestration_v2"]},
                    approvals=list(run.get("pending_approvals", [])),
                    requested_step_id=requested_step_id,
                )
            except Exception as exc:
                await log_refusal(
                    status_code=500,
                    detail="workflow_control_failed",
                    lease=lease_result,
                    recovery=recovery_result,
                    transition=transition_result,
                )
                raise HTTPException(status_code=500, detail="workflow_control_failed") from exc

        safe_target = _safe_operator_recovery_target(target)
        await _workflow_session_fence(request, revocation_scope)
        await audit_repository.log_event(
            session_id=run.get("session_id") if isinstance(run.get("session_id"), str) else None,
            actor="operator",
            event_type="workflow_control",
            tool_name=_safe_workflow_token(run.get("tool_name"), fallback="workflow"),
            risk_level=str(run.get("risk_level") or "medium"),
            policy_mode=get_current_tool_policy_mode(),
            summary="Workflow operator control recorded",
            details={
                "run_identity_digest": _workflow_identity_digest(run_identity),
                "workflow_name": _safe_workflow_token(run.get("workflow_name"), fallback="workflow"),
                "action": _safe_workflow_action(action),
                "target": safe_target["target"],
                "target_digest": safe_target["target_digest"],
                "step_id": safe_step_id,
                "action_handle_digest": (
                    _workflow_identity_digest(
                        json.dumps(req.action_handle, sort_keys=True, separators=(",", ":"))
                    )
                    if req.action_handle is not None
                    else None
                ),
                "external_action_allowed": False,
                "control_receipt": _safe_workflow_receipt(control_result.get("receipt")),
                "lease_receipt": _safe_workflow_receipt(lease_result.get("receipt"))
                if isinstance(lease_result, dict)
                else None,
                "recovery_receipt": _safe_workflow_receipt(recovery_result.get("receipt"))
                if isinstance(recovery_result, dict)
                else None,
                "transition_receipt": _safe_workflow_receipt(transition_result.get("receipt"))
                if isinstance(transition_result, dict)
                else None,
            },
        )

        await _workflow_session_fence(request, revocation_scope)
        refreshed_run = await _find_workflow_run_for_control(run_identity)
        await _workflow_session_fence(request, revocation_scope)
        return {
            "run_identity": _safe_workflow_identity(run_identity),
            "workflow_name": _safe_workflow_token(run.get("workflow_name"), fallback="workflow"),
            "action": action,
            "status": "recorded",
            "external_action_allowed": False,
            "control_receipt": _safe_workflow_receipt(control_result.get("receipt")),
            "lease_receipt": _safe_workflow_receipt(lease_result.get("receipt"))
            if isinstance(lease_result, dict)
            else None,
            "recovery_receipt": _safe_workflow_receipt(recovery_result.get("receipt"))
            if isinstance(recovery_result, dict)
            else None,
            "transition_receipt": _safe_workflow_receipt(transition_result.get("receipt"))
            if isinstance(transition_result, dict)
            else None,
            "resume_plan": _safe_workflow_resume_plan(resume_plan),
            "run": _safe_workflow_run_projection(refreshed_run or run),
        }
    except RuntimeRevokedError as exc:
        raise HTTPException(
            status_code=401,
            detail={"code": "session_revoked", "message": "Operator session was revoked during workflow control."},
        ) from exc
    except HTTPException:
        raise
    except Exception:
        try:
            assert_runtime_not_revoked()
            await _record_workflow_route_receipt(
                event_type="workflow_control_failed",
                session_id=active_session_id,
                run_identity=run_identity,
                action=action,
                status_code=500,
                detail="workflow_control_failed",
                workflow_name=run.get("workflow_name") if isinstance(run, dict) else None,
                step_id=req.step_id,
            )
        except Exception:
            pass
        raise
    finally:
        await _end_rest_revocation_watch(revocation_scope)
        reset_runtime_context(tokens)

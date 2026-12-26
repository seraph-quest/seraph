"""Owner-bound reusable guardian routines.

This module deliberately keeps routine metadata small.  Source observation,
package governance, approvals, and external follow-through remain owned by
their existing services; a routine only stores verified provenance and binds a
fresh invocation to current identities before delegating.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import uuid
from typing import Any, AsyncIterator, Mapping

import yaml  # type: ignore[import-untyped]

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from config.settings import settings
from src.approval.repository import approval_repository, fingerprint_tool_call, _approval_expiry
from src.db import engine as db_engine
from src.db.models import (
    Goal,
    GuardianDecisionPacket,
    GuardianRoutine,
    GuardianRoutineVersion,
    ProcedureV2Binding,
    WorkBoardAttempt,
    WorkBoardLink,
    WorkBoardRoutineBinding,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.extensions.capability_pack import (
    CapabilityPackLifecycle,
    capability_pack_digest,
    parse_capability_pack_manifest,
    validate_capability_pack_path,
)
from src.extensions.github_followthrough import (
    GitHubFollowthroughError,
    GitHubFollowthroughService,
    JOB_KIND as GITHUB_FOLLOWTHROUGH_JOB_KIND,
    PrepareRequest,
    ROUTINE_BINDING_KEYS,
    ROUTINE_PUBLICATION_CHILD_JOB_KIND,
    _operation_id,
)
from src.extensions.workspace_package import (
    save_workspace_contribution,
    workspace_capability_package_root,
)
from src.guardian.source_watch import source_watch_service
from src.security.trust_contract import AuthorityGrant
from src.tools.filesystem_tool import (
    _read_workspace_text_bounded,
    _safe_resolve,
    _write_workspace_text_bounded,
)
from src.work_board.contracts import WorkBoardOwner, WorkBoardTaskCreate
from src.work_board.repository import (
    BoardError,
    WorkBoardRepository,
    _safe_receipt_refs,
    safe_sha256_digest,
    safe_workflow_run_id,
)
from src.workflows.job_runtime import (
    DurableJobIdentity,
    DurableJobSpec,
    DurableJobTransitionError,
    UNRESOLVED_EFFECT_STATUSES,
    _serialize,
    durable_job_repository,
)
from src.workflows.routine_templates import (
    render_runbook,
    render_workflow,
    routine_slug,
    validate_generated_files,
)
from src.workflows.routine_contracts import (
    _ROUTINE_NAME_PATTERN,
    RoutineActivateRequest,
    RoutineError,
    RoutineExecuteRequest,
    RoutineFromBoardCreateRequest,
    RoutineFromBoardPreviewRequest,
    RoutineFromRunRequest,
    RoutineInstallRequest,
    RoutineInvokeRequest,
    RoutinePackageActivationRequest,
    RoutinePackageDecisionRequest,
    RoutinePackageRequest,
    RoutinePublicationRequest,
    RoutineRecoverRequest,
    RoutineRevisionRequest,
    RoutineRollbackRequest,
    RoutineVersionRequest,
)
from src.workflows.routine_steps import RoutineStepContext, github_followthrough, guardian_watch_run
from src.memory.procedure_recommendations import ProcedureFeedbackRequest
from src.memory.procedure_recommendation_job import ProcedureRecommendationRequest, ProcedureRecommendationCancelRequest
from src.workflows.procedure_contracts import (
    ROUTINE_V2_CAPABILITY_VERSION,
    build_procedure_plan,
    get_procedure_template,
    plan_digest,
    validate_procedure_plan,
)
from src.workflows.procedure_service import (
    ProcedureV2CreateRequest,
    ProcedureV2Error,
    ProcedureV2InvokeRequest,
    ProcedureV2PreviewRequest,
    ProcedureV2ScheduleRequest,
    ProcedureV2Service,
    V2InvocationDescriptor,
    _proof_digest,
    _plan_step_input_digests,
    _validated_immutable_step_inputs,
)

from src.workflows.routines_helpers import (
    APPROVAL_TTL_SECONDS,
    BOARD_ROUTINE_INPUT_SCHEMA_VERSION,
    BOARD_ROUTINE_NAMESPACE,
    BOARD_ROUTINE_PREVIEW_TTL_SECONDS,
    ROUTINE_CAPABILITY_VERSION,
    ROUTINE_DEADLINE_SECONDS,
    ROUTINE_INSTALL_STAGING_ROOT,
    ROUTINE_INSTALL_TOOL,
    ROUTINE_INVOKE_TOOL,
    ROUTINE_MAX_RUNTIME_SECONDS,
    ROUTINE_PACK_CAPABILITY_ID,
    ROUTINE_PACK_INPUTS,
    ROUTINE_PACK_ROOT,
    ROUTINE_PACK_RUNBOOK_REFERENCE,
    ROUTINE_PACK_SCHEMA_VERSION,
    ROUTINE_PACK_STEP_CONTRACT,
    ROUTINE_SERVICE_ID,
    _SAFE_APPROVAL_CLEANUP_OUTCOMES,
    _bind_board_attempt_readbacks,
    _bind_board_task_artifacts,
    _bind_guardian_packet_artifacts,
    _board_canonical_digest,
    _board_invocation_input_descriptor,
    _board_projection_run_id,
    _bounded_runtime_seconds,
    _child_job_id,
    _cleanup_install_staging_root,
    _create_once_workspace_text,
    _dump,
    _expected_publication_job_id,
    _job_checkpoint,
    _job_checkpoint_any,
    _load,
    _now,
    _operator_has_grant,
    _owner_matches,
    _preview_bucket,
    _preview_expiry,
    _publication_binding_checkpoint,
    _read_board_invocation_input,
    _remaining_runtime_seconds,
    _restore_install_files,
    _routine_approval_scope,
    _routine_install_staging_root,
    _routine_pack_id,
    _routine_pack_manifest_payload,
    _routine_pack_root,
    _routine_pack_runbook_payload,
    _routine_pack_token,
    _routine_reason_code,
    _safe_board_evidence_refs,
    _safe_board_id,
    _safe_invocation_uuid,
    _safe_routine_provenance,
    _same_revision,
    _sha,
    _snapshot_install_files,
    _staged_install_entries,
    _strict_board_evidence_refs,
    _utc,
    _validate_routine_pack_runbook,
    _verified_readback,
)
from src.workflows.routines_packages import RoutinePackagesMixin
from src.workflows.routines_board import RoutineBoardMixin
from src.workflows.routines_admission import RoutineAdmissionMixin
from src.workflows.routines_install import RoutineInstallMixin
from src.workflows.routines_execution import RoutineExecutionMixin


class RoutineService(
    RoutinePackagesMixin,
    RoutineBoardMixin,
    RoutineAdmissionMixin,
    RoutineInstallMixin,
    RoutineExecutionMixin,
):
    """Small service over existing package, watch, approval, and job stores."""



routine_service = RoutineService()
routine_router = APIRouter(prefix="/capabilities/routines")


def _operator(request: Request):
    from src.api.capabilities import _require_authenticated_capability_operator

    return _require_authenticated_capability_operator(request)


def _http_error(exc: RoutineError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)})


def _procedure_http_error(exc: ProcedureV2Error) -> HTTPException:
    detail = {
        "code": exc.code,
        "message": str(exc),
        "recovery_action": exc.recovery_action,
        "retryable": exc.retryable,
        "binding_id": exc.binding_id,
        "audit_receipt_id": exc.audit_receipt_id,
    }
    return HTTPException(status_code=exc.status_code, detail=detail)


@routine_router.get("")
async def list_routines(request: Request):
    operator = _operator(request)
    from src.auth.ownership import selected_read_scopes, selected_read_principal, RECOVERED_FIELDS
    recovered = await selected_read_scopes(operator, "routine")
    routines = await routine_service.list(owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    for routine_id, historical_owner in recovered.items():
        routine = await routine_service.read(routine_id, owner_principal_id=await selected_read_principal(operator, "routine", routine_id), owner_session_id=historical_owner)
        routine.update(RECOVERED_FIELDS)
        routines.append(routine)
    return {"routines": routines}


@routine_router.get("/{routine_id}")
async def get_routine(routine_id: str, request: Request):
    operator = _operator(request)
    from src.auth.ownership import selected_read_scopes, selected_read_principal, RECOVERED_FIELDS
    recovered = await selected_read_scopes(operator, "routine")
    try:
        routine = await routine_service.read(routine_id, owner_principal_id=(await selected_read_principal(operator, "routine", routine_id)) if routine_id in recovered else operator.principal.principal_id, owner_session_id=recovered.get(routine_id, operator.session_id))
        if routine_id in recovered:
            routine.update(RECOVERED_FIELDS)
        return routine
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/from-run")
async def create_routine(req: RoutineFromRunRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.from_run(req, owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/from-board/preview")
async def preview_board_routine(req: RoutineFromBoardPreviewRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.preview_from_board(
            req,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/from-board")
async def create_board_routine(req: RoutineFromBoardCreateRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.create_from_board(
            req,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/from-tasks/preview")
async def preview_procedure_from_tasks(req: ProcedureV2PreviewRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.preview_from_tasks(
            req,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
    except ProcedureV2Error as exc:
        raise _procedure_http_error(exc) from exc


@routine_router.post("/from-tasks")
async def create_procedure_from_tasks(req: ProcedureV2CreateRequest, request: Request):
    operator = _operator(request)
    try:
        payload, status_code = await routine_service.create_from_tasks(
            req,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
        return JSONResponse(status_code=status_code, content=payload)
    except ProcedureV2Error as exc:
        raise _procedure_http_error(exc) from exc


@routine_router.post("/{routine_id}/versions/{version}/package/preview")
async def preview_routine_package(routine_id: str, version: int, req: RoutinePackageRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.package_preview(
            routine_id,
            version,
            expected_routine_revision=req.expected_routine_revision,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.get("/{routine_id}/versions/{version}/export")
async def export_routine_procedure(routine_id: str, version: int, request: Request):
    """Download the authenticated owner's exact installed procedure version."""

    operator = _operator(request)
    try:
        return await routine_service.export_procedure(
            routine_id,
            version,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/versions/{version}/package/review")
async def review_routine_package(routine_id: str, version: int, req: RoutinePackageRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.review_package(
            routine_id,
            version,
            expected_routine_revision=req.expected_routine_revision,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/versions/{version}/package/approvals")
async def prepare_routine_package_approval(routine_id: str, version: int, req: RoutinePackageRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.prepare_package_approval(
            routine_id,
            version,
            expected_routine_revision=req.expected_routine_revision,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/versions/{version}/package/approvals/{approval_id}/decision")
async def decide_routine_package_approval(
    routine_id: str,
    version: int,
    approval_id: str,
    req: RoutinePackageDecisionRequest,
    request: Request,
):
    operator = _operator(request)
    try:
        return await routine_service.decide_package_approval(
            routine_id,
            version,
            approval_id,
            req,
            expected_routine_revision=req.expected_routine_revision,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/versions/{version}/package/activate")
async def activate_routine_package(
    routine_id: str,
    version: int,
    req: RoutinePackageActivationRequest,
    request: Request,
):
    operator = _operator(request)
    try:
        return await routine_service.activate_package(
            routine_id,
            version,
            req,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/versions")
async def add_routine_version(routine_id: str, req: RoutineVersionRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.add_version(routine_id, req, owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/install")
async def install_routine(routine_id: str, req: RoutineInstallRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.install(routine_id, req, owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/activate")
async def activate_routine(routine_id: str, req: RoutineActivateRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.activate(routine_id, req, owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/invoke")
async def invoke_routine(routine_id: str, req: RoutineInvokeRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.invoke(routine_id, req, owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/invoke-v2")
async def invoke_procedure_v2(routine_id: str, req: ProcedureV2InvokeRequest, request: Request):
    operator = _operator(request)
    try:
        payload, status_code = await routine_service.invoke_v2(
            routine_id,
            req,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
        return JSONResponse(status_code=status_code, content=payload)
    except ProcedureV2Error as exc:
        raise _procedure_http_error(exc) from exc


@routine_router.post("/{routine_id}/outcomes/{task_id}/feedback")
async def record_procedure_outcome_feedback(
    routine_id: str, task_id: str, req: ProcedureFeedbackRequest, request: Request,
):
    operator = _operator(request)
    from src.memory.procedure_recommendations import record_procedure_feedback
    from src.work_board.repository import BoardError
    try:
        async with db_engine.get_session() as db:
            return await record_procedure_feedback(db, operator, routine_id=routine_id,
                task_id=task_id, request=req)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@routine_router.get("/{routine_id}/outcomes")
async def list_procedure_outcomes(routine_id: str, version: int, expected_routine_revision: int,
                                 goal_id: str, expected_goal_revision: int, request: Request):
    from src.memory.procedure_recommendations import resolve_scope, canonical_procedure_membership, MANUAL_DISCLOSURE, QUALITY_DISCLOSURE
    from sqlalchemy import text
    try:
        async with db_engine.get_session() as db:
            await db.execute(text("BEGIN"))
            scope = await resolve_scope(db, _operator(request), routine_id=routine_id, version=version,
                routine_revision=expected_routine_revision, goal_id=goal_id, goal_revision=expected_goal_revision)
            token = await canonical_procedure_membership(db, scope)
            return {"included_count": token["task_count"], "membership_digest": token["membership_digest"],
                "manual_disclosure": MANUAL_DISCLOSURE, "quality_disclosure": QUALITY_DISCLOSURE,
                "outcomes": [{"task_id": item["task"]["task_id"], "task_revision": item["task"]["task_revision"],
                    "status": item["task"]["status"], "attempt_id": item["attempt"]["attempt_id"] if item["attempt"] else None,
                    "attempt_fence": item["attempt"]["fencing_token"] if item["attempt"] else None,
                    "feedback": item["effective_feedback_tip"]["label"] if item["effective_feedback_tip"] else None,
                    "feedback_event_id": item["feedback_tip"]["event_id"] if item["feedback_tip"] else None,
                    "feedback_current": item["effective_feedback_tip"] is not None,
                    "feedback_history_label": item["feedback_tip"]["label"] if item["feedback_tip"] else None,
                    "feedback_history_count": item["feedback_count"], "feedback_allowed": item["feedback_allowed"],
                    "reason_code": "feedback_outcome_stale" if item["feedback_tip"] and not item["effective_feedback_tip"] else None}
                    for item in token["members"]]}
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@routine_router.post("/{routine_id}/recommendations")
async def prepare_procedure_recommendation(routine_id: str, req: ProcedureRecommendationRequest, request: Request):
    from src.memory.procedure_recommendation_job import prepare_recommendation
    operator = _operator(request)
    try:
        return await prepare_recommendation(operator, routine_id, req)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@routine_router.get("/{routine_id}/recommendations")
async def find_procedure_recommendation(routine_id: str, version: int, expected_routine_revision: int,
                                       goal_id: str, expected_goal_revision: int, request_uuid: str, request: Request):
    from src.memory.procedure_recommendation_job import find_recommendation
    try:
        req = ProcedureRecommendationRequest(version=version, expected_routine_revision=expected_routine_revision,
            goal_id=goal_id, expected_goal_revision=expected_goal_revision, request_uuid=request_uuid)
        return await find_recommendation(_operator(request), routine_id, req)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@routine_router.get("/{routine_id}/recommendations/{job_id}")
async def inspect_procedure_recommendation(routine_id: str, job_id: str, request: Request):
    from src.memory.procedure_recommendation_job import inspect_recommendation
    operator = _operator(request)
    try:
        return await inspect_recommendation(operator, routine_id, job_id)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@routine_router.post("/{routine_id}/recommendations/{job_id}/cancel")
async def cancel_procedure_recommendation(routine_id: str, job_id: str, req: ProcedureRecommendationCancelRequest, request: Request):
    from src.memory.procedure_recommendation_job import cancel_recommendation
    try:
        return await cancel_recommendation(_operator(request), routine_id, job_id, req)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@routine_router.get("/{routine_id}/preference")
async def read_current_procedure_preference(routine_id: str, version: int, expected_routine_revision: int,
                                          goal_id: str, expected_goal_revision: int, request: Request):
    from src.memory.procedure_selection import current_procedure_preference
    try:
        return await current_procedure_preference(_operator(request), routine_id=routine_id, version=version,
            routine_revision=expected_routine_revision, goal_id=goal_id, goal_revision=expected_goal_revision)
    except BoardError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": str(exc)}) from exc


@routine_router.post("/{routine_id}/schedule-v2")
async def schedule_procedure_v2(routine_id: str, req: ProcedureV2ScheduleRequest, request: Request):
    operator = _operator(request)
    try:
        payload, status_code = await routine_service.schedule_v2(
            routine_id,
            req,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
        )
        return JSONResponse(status_code=status_code, content=payload)
    except ProcedureV2Error as exc:
        raise _procedure_http_error(exc) from exc


@routine_router.post("/{routine_id}/invocations/{job_id}/execute")
async def execute_routine(routine_id: str, job_id: str, req: RoutineExecuteRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.execute_invocation(routine_id, job_id, req, owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/invocations/{job_id}/prepare-publication")
async def prepare_routine_publication(routine_id: str, job_id: str, req: RoutinePublicationRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.prepare_publication(
            routine_id,
            job_id,
            req,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
            external_mutation_granted=_operator_has_grant(operator, AuthorityGrant.EXTERNAL_MUTATION),
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/pause")
async def pause_routine(routine_id: str, req: RoutineRevisionRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.pause_or_revoke(routine_id, state="paused", expected_revision=req.expected_routine_revision, reason=req.reason, owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/revoke")
async def revoke_routine(routine_id: str, req: RoutineRevisionRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.pause_or_revoke(routine_id, state="revoked", expected_revision=req.expected_routine_revision, reason=req.reason, owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/rollback")
async def rollback_routine(routine_id: str, req: RoutineRollbackRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.rollback(routine_id, req, owner_principal_id=operator.principal.principal_id, owner_session_id=operator.session_id)
    except RoutineError as exc:
        raise _http_error(exc) from exc


@routine_router.post("/{routine_id}/invocations/{job_id}/recover")
async def recover_routine(routine_id: str, job_id: str, req: RoutineRecoverRequest, request: Request):
    operator = _operator(request)
    try:
        return await routine_service.recover(
            routine_id,
            job_id,
            owner_principal_id=operator.principal.principal_id,
            owner_session_id=operator.session_id,
            external_mutation_granted=_operator_has_grant(operator, AuthorityGrant.EXTERNAL_MUTATION),
        )
    except RoutineError as exc:
        raise _http_error(exc) from exc


__all__ = [
    "ProcedureV2CreateRequest",
    "ProcedureV2Error",
    "ProcedureV2InvokeRequest",
    "ProcedureV2PreviewRequest",
    "ProcedureV2ScheduleRequest",
    "RoutineError",
    "RoutineFromBoardCreateRequest",
    "RoutineFromBoardPreviewRequest",
    "RoutinePackageActivationRequest",
    "RoutinePackageDecisionRequest",
    "RoutinePackageRequest",
    "RoutineService",
    "routine_router",
    "routine_service",
]

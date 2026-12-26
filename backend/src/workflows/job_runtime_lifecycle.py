"""Lifecycle CAS transitions, cancellation, approval resume, and lease management.

Extracted from ``src/workflows/job_runtime.py`` (#1520).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Iterable

from sqlalchemy import and_, false, func, or_, text, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased
from sqlmodel import col, select

from src.artifacts.registry import build_artifact_record
from src.db.models import ApprovalRequest, Goal, GuardianRoutine, GuardianRoutineVersion, WorkflowRunState
from src.db.session_refs import ensure_sessions_exist
from src.utils.canonical import as_utc, digest
from src.workflows.job_runtime_contracts import (
    BrowserPhysicalCleanupOwner,
    CONNECTOR_READ_JOB_KIND,
    CONNECTOR_SEND_JOB_KIND,
    ConnectedSourcePhysicalCleanupOwner,
    DEPENDENCY_FAILURE_STATUSES,
    DEPENDENCY_UNRESOLVED_STATUSES,
    DURABLE_JOB_RECORD_SCHEMA_VERSION,
    DURABLE_JOB_STATUSES,
    DURABLE_JOB_TERMINAL_STATUSES,
    DURABLE_JOB_TRANSITIONS,
    DurableJobAdmissionDenied,
    DurableJobError,
    DurableJobIdempotencyConflict,
    DurableJobIdentity,
    DurableJobLeaseError,
    DurableJobNotFound,
    DurableJobRoutinePublicationAdmissionGuard,
    DurableJobSpec,
    DurableJobTransitionError,
    EFFECT_RECONCILIATION_REQUIRED_REASONS,
    FENCED_LEASE_JOB_KINDS,
    NativePhysicalCleanupBinding,
    NativePhysicalCleanupProof,
    NodeProcessCleanupSettlement,
    RECONCILIATION_RECEIPT_FIELDS,
    RECONCILIATION_RECEIPT_STATUSES,
    REMOTE_INFERENCE_EFFECT_STATUSES,
    REMOTE_INFERENCE_RECEIPT_FIELDS,
    REMOTE_INFERENCE_RECEIPT_STATUSES,
    SEAM_ADMITTED_SEND_KINDS,
    SINGLE_REMOTE_CALL_JOB_KINDS,
    UNCERTAIN_EXTERNAL_EFFECT_STATUSES,
    UNRESOLVED_EFFECT_STATUSES,
    UNSAFE_RETRY_REASONS,
    _REPO_REPAIR_RESERVATION_CHECKPOINT_IDS,
    _jr_canonical,
    _jr_get_session,
    _jr_serialize,
    _jr_utc_now,
    _DurableJobHost,
    _jr_verify_native_child_sql_scope,
    native_physical_cleanup_binding_payload,
)
from src.workflows.job_runtime_helpers import (
    _admission_conflicts,
    _append_goal_fence_condition,
    _append_parent_fence_condition,
    _append_stale_goal_revision_condition,
    _assert_canonical_goal_fence,
    _authority_approval_id,
    _authority_budget_microusd,
    _binding,
    _bounded_checkpoint_receipts,
    _bounded_effect_ledger,
    _bounded_identifier,
    _canonical_goal_max_outstanding,
    _canonical_reconciliation_receipt,
    _canonical_remote_inference_receipt,
    _cleanup_reservation_pending,
    _deadline_expired,
    _deadline_identity,
    _deduped_admission,
    _dependency_ids,
    _effect_is_unresolved,
    _effect_ledger_or_raise,
    _effect_recovery_state,
    _general_task_approval_wait,
    _github_recovery_history,
    _goal_authority_binding,
    _goal_owner_binding,
    _goal_revision,
    _is_typed_admission_receipt,
    _job_effect_ledger,
    _job_has_unsafe_effects,
    _json_load,
    _native_physical_witness,
    _normalized_json_list,
    _positive_revision,
    _reconciliation_matches_effect,
    _remote_terminal_recovery_readback,
    _restart_recovery_plan,
    _restart_recovery_state,
    _retry_reconciliation_marker_matches,
    _revision,
    _rowcount_is_one,
    _safe_durable_authority,
    _safe_durable_inputs,
    _safe_inputs_digest,
    _safe_routine_publication_binding,
    _safe_structure,
    _single_call_terminal_settlement,
    _string_list,
    _terminal_remote_settlement_effect,
    _text,
    _validate_admission_authority,
    _validate_approval_resume_receipt,
    _validate_no_effect_retry_receipt,
    _validate_owner_fields,
    _validate_retry_actor,
    _verified_readback_exists,
    durable_lease_id,
    native_external_effect_state,
)

# Route patchable hooks through src.workflows.job_runtime so existing
# monkeypatches on the facade module remain effective.
_utc_now = _jr_utc_now
_as_utc = as_utc
_canonical = _jr_canonical
_digest = digest
_serialize = _jr_serialize
_verify_native_child_sql_scope = _jr_verify_native_child_sql_scope
get_session = _jr_get_session


class _DurableJobLifecycleMixin(_DurableJobHost):
    async def transition_job(
        self,
        job_id: str,
        to_status: str,
        *,
        owner: str | None = None,
        fencing_token: int | None = None,
        expected_state: str | None = None,
        expected_status: str | None = None,
        expected_revision: int | None = None,
        expected_fencing_token: int | None = None,
        reason: str | None = None,
        result: Any = None,
        result_summary: str | None = None,
        approval_resume_receipt: Mapping[str, Any] | None = None,
        terminal_authority_check: Callable[[Any, Any], Awaitable[None]] | None = None,
        cancellation_authority_check: Callable[[Any, Any], Awaitable[None]] | None = None,
        queue_authority_check: Callable[[Any, Any], Awaitable[None]] | None = None,
        opportunity_preference_witness=None,
        near_text_witness=None,
        near_text_policy_scope=None,
        _general_task_resume_witness=None,
        _repository_publication_witness=None,
        _repository_uncertainty_witness=None,
    ) -> dict[str, Any]:
        if to_status not in DURABLE_JOB_STATUSES:
            raise DurableJobTransitionError(f"unknown durable job status: {to_status}")
        async with self._session() as db:
            # A capability-specific terminal guard must observe its owner,
            # consent, and artifact rows in the same serialized transaction as
            # the root CAS.  SQLite otherwise permits a stale read snapshot
            # between the caller's last preflight and this transition.
            from src.memory.evidence_dependencies import stage_run_dependencies, recheck_run_dependencies
            staged_dependencies = None
            preflight_run = await self._fetch(db, job_id)
            if preflight_run.job_kind == "audio_transcription_v1":
                raise DurableJobTransitionError("audio_paired_writer_required")
            if to_status == "queued" and preflight_run.job_kind == "agent.task.v1":
                from src.workflows.general_task_guard import read_manifest
                native_manifest = read_manifest(preflight_run)
                if native_manifest is not None:
                    raise DurableJobTransitionError("native parent phases require the paired manifest resume writer")
            general_resume_guard = (
                to_status == "queued" and _general_task_approval_wait(preflight_run)
            )
            near_queue_guard = preflight_run.job_kind == "inference.near-text.v1" and to_status == "queued"
            repository_publication_guard = (
                preflight_run.job_kind == "engineering.repo-publication.v1" and to_status == "queued"
            )
            if _repository_publication_witness is not None and not repository_publication_guard:
                raise DurableJobTransitionError("repository publication witness does not match this capability")
            if near_queue_guard or near_text_policy_scope is not None:
                if to_status != "queued":
                    raise DurableJobTransitionError("NEAR policy scope is only valid for queueing")
                from src.work_board.near_text_native import validate_native_policy_scope
                validate_native_policy_scope(near_text_policy_scope, run_or_identity=preflight_run,
                    phase="queue", witness=near_text_witness)
            if str(preflight_run.status) in DURABLE_JOB_TERMINAL_STATUSES and cancellation_authority_check is None:
                # Exact historical replay admits no contact/source use. Keep
                # the original canonical Goal fence, then return the existing
                # terminal result before inspecting mutable dependencies.
                if to_status not in {'failed', 'cancelled'}:
                    await _assert_canonical_goal_fence(db, goal_id=preflight_run.goal_id,
                        goal_revision=preflight_run.goal_revision, owner_kind=preflight_run.owner_kind,
                        owner_principal_id=preflight_run.owner_principal_id, session_id=preflight_run.session_id,
                        authority=preflight_run.declared_authority_json)
                if str(preflight_run.status) != to_status:
                    raise DurableJobTransitionError(f'terminal job cannot transition {preflight_run.status} -> {to_status}')
                db.expunge(preflight_run)
                return _serialize(preflight_run, receipt={'kind': 'transition', 'status': 'deduped',
                    'terminal_noop': True, 'revision': _revision(preflight_run)})
            dependency_guard = (preflight_run.job_kind in {'browser_public_task',
                'work.evidence-dossier.v1', 'work.local-evidence-report.v1'}
                and to_status in {'queued', 'running', 'succeeded', 'degraded'})
            guardian_queue_guard = preflight_run.job_kind == "guardian_opportunity_assess" and to_status == "queued"
            preference_guard = preflight_run.job_kind == "memory.opportunity-preference.v1" and to_status in {"queued", "succeeded", "degraded"}
            from src.workflows.general_task_guard import requires_native_writer, verify_native_writer
            native_writer = requires_native_writer(preflight_run)
            if dependency_guard:
                staged_dependencies = await stage_run_dependencies(db, preflight_run)
            from src.workflows.general_task_guard import stage_native_journal
            await stage_native_journal(db, preflight_run)
            if native_writer and preflight_run.job_kind == 'general_task_native_tool_v1' and to_status in {'succeeded', 'degraded'}:
                from src.workflows.general_task_guard import stage_positive_parent, child_binding
                await stage_positive_parent(self, db, child_binding(preflight_run).parent_job_id)
            await db.rollback()
            near_writer_started = False
            general_writer_started = False
            if queue_authority_check is not None and to_status != "queued":
                raise DurableJobTransitionError("queue authority applies only to queueing")
            if (terminal_authority_check is not None and to_status in {"succeeded", "degraded"}) or dependency_guard or cancellation_authority_check is not None or queue_authority_check is not None or guardian_queue_guard or preference_guard or near_queue_guard or general_resume_guard or native_writer or repository_publication_guard or _repository_uncertainty_witness is not None:
                bind = db.get_bind()
                dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
                if dialect_name == "sqlite":
                    await db.execute(text("BEGIN IMMEDIATE"))
                    near_writer_started = near_queue_guard
                    general_writer_started = general_resume_guard
            run = await self._fetch(db, job_id)
            if native_writer and run.job_kind == "agent.task.v1":
                await verify_native_writer(self, db, run)
                if to_status in {'queued', 'running', 'succeeded', 'degraded'}:
                    from src.workflows.general_task_guard import check_native_writer_source
                    await check_native_writer_source(db, run)
            elif native_writer and to_status in {"succeeded", "degraded"}:
                from src.workflows.general_task_guard import assert_general_task_child_terminal_current
                await assert_general_task_child_terminal_current(self, db, run)
            if to_status == "queued" and _general_task_approval_wait(run):
                if not general_writer_started or _general_task_resume_witness is None:
                    raise DurableJobTransitionError(
                        "general task approval resume requires current validated authority"
                    )
                try:
                    from src.work_board.general_task_approval import recheck_resume_witness
                    await recheck_resume_witness(db, run, _general_task_resume_witness)
                except Exception as exc:
                    raise DurableJobTransitionError(
                        "general task approval resume requires current validated authority"
                    ) from exc
            elif _general_task_resume_witness is not None:
                raise DurableJobTransitionError("general task approval witness does not match the paused root")
            if near_queue_guard:
                if not near_writer_started:
                    raise DurableJobTransitionError("near_policy_writer_required")
                from src.work_board.near_text_native import enter_native_policy_scope, recheck_native_queue
                enter_native_policy_scope(near_text_policy_scope, db=db, run_or_identity=run,
                    phase="queue", witness=near_text_witness)
                await recheck_native_queue(db,run,witness=near_text_witness)
            if preference_guard:
                from src.work_board.opportunity_preference_native import recheck_native
                await recheck_native(db,run,witness=opportunity_preference_witness,terminal=to_status in {"succeeded","degraded"})
            if guardian_queue_guard and run.status == "blocked":
                from src.guardian.opportunity_runtime import guard_recovered_queue
                await guard_recovered_queue(db, run)
            if cancellation_authority_check is not None:
                if to_status != "cancelled":
                    raise DurableJobTransitionError("cancellation authority applies only to cancellation")
                await cancellation_authority_check(db, run)
            if dependency_guard:
                await recheck_run_dependencies(db, run, staged_dependencies)
            if to_status not in {"failed", "cancelled"}:
                await _assert_canonical_goal_fence(
                    db,
                    goal_id=getattr(run, "goal_id", None),
                    goal_revision=getattr(run, "goal_revision", None),
                    owner_kind=_text(getattr(run, "owner_kind", None)),
                    owner_principal_id=getattr(run, "owner_principal_id", None),
                    session_id=getattr(run, "session_id", None),
                    authority=getattr(run, "declared_authority_json", None),
                )
            current = str(run.status)
            if current in DURABLE_JOB_TERMINAL_STATUSES:
                if current == to_status:
                    # Terminal rows deliberately clear their lease.  Replaying
                    # the same terminal command after a crash must therefore
                    # be a side-effect-free no-op even when the caller still
                    # has stale expected revision/owner/fence values.  A
                    # different terminal command remains a typed conflict.
                    db.expunge(run)
                    return _serialize(
                        run,
                        receipt={
                            "kind": "transition",
                            "status": "deduped",
                            "terminal_noop": True,
                            "revision": _revision(run),
                        },
                    )
                raise DurableJobTransitionError(f"terminal job cannot transition {current} -> {to_status}")
            expected_state = expected_state or expected_status
            if expected_state is not None and current != expected_state:
                raise DurableJobTransitionError(
                    f"durable job state changed (expected={expected_state}, current={current})"
                )
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            if (current == "paused" and to_status == "queued"
                    and run.job_kind in SEAM_ADMITTED_SEND_KINDS and queue_authority_check is None):
                # #1386: fail closed, as the GitHub publication (#1335). An approved send or
                # write is queued only by its own ``execute``, whose mail or calendar seam
                # admits the attempt inside this writer; any other caller is refused before
                # the deadline rewrite, the lease or the approval is touched.
                raise DurableJobTransitionError(
                    "approved send resume requires its capability admission"
                )
            if run.job_kind == CONNECTOR_SEND_JOB_KIND and current == "unknown_external_effect":
                # #1309 slice 4: an uncertain connector send leaves that state only through its
                # readback (``connectors.sender.readback_send``); no generic cancel, block or fail
                # may hide that it may have been sent.
                raise DurableJobTransitionError(
                    "an uncertain connector send is resolved only by its readback"
                )
            if to_status == "queued" and run.job_kind == CONNECTOR_SEND_JOB_KIND and queue_authority_check is None:
                # #1309 slice 4: a connector send is queued only by ``connectors.sender``, whose check
                # consumes the exact approval, claims the send-once intent and asks the connectors seam
                # inside this writer. Any other queueing (a generic resume or queue) is refused here.
                raise DurableJobTransitionError(
                    "connector send queueing requires its capability admission"
                )
            if current in {"blocked", "failed"} and to_status == "queued" and _cleanup_reservation_pending(run):
                raise DurableJobTransitionError(
                    "private artifact cleanup is reserved; reconcile the exact cleanup receipt before resume"
                )
            expected_fence = (
                int(expected_fencing_token)
                if expected_fencing_token is not None
                else (int(fencing_token) if fencing_token is not None else int(run.fencing_token or 0))
            )
            if expected_fencing_token is not None and int(fencing_token or expected_fence) != expected_fence:
                raise DurableJobLeaseError("durable job fencing token is stale")
            if to_status == "queued" and _deadline_expired(run):
                if current == "failed":
                    raise DurableJobTransitionError("job deadline has expired")
                if current in {"accepted", "awaiting_approval", "paused", "blocked"}:
                    # A resume/queue request after the deadline is a durable
                    # failure receipt, never a fresh runnable attempt.
                    to_status = "failed"
                    reason = "deadline_expired"
            effect_ledger: list[dict[str, Any]] | None = None
            approval_resume_record: dict[str, Any] | None = None
            approval_request_record: dict[str, Any] | None = None
            if current == "awaiting_approval" and to_status == "queued":
                if approval_resume_receipt is None:
                    raise DurableJobTransitionError(
                        "illegal approval resume requires a current authenticated approval"
                    )
                if run.job_kind == "github_followthrough_v1" and queue_authority_check is None:
                    # #1335: fail closed. A GitHub publication's approval is consumed only
                    # by a transition the GitHub seam admits inside this writer
                    # (``GitHubFollowthroughService.execute``); any other caller is refused
                    # before the approval is touched.
                    raise DurableJobTransitionError(
                        "github publication approval resume requires its capability admission"
                    )
                approval_resume_record = _validate_approval_resume_receipt(
                    run,
                    approval_resume_receipt,
                    now=_utc_now(),
                )
                if repository_publication_guard:
                    from src.workflows.repo_repair_source import validate_repository_publication_in_writer
                    await validate_repository_publication_in_writer(db, _repository_publication_witness,
                        publication_run=run)
                effect_ledger = _effect_ledger_or_raise(run.effect_receipts_json)
                if _job_has_unsafe_effects(effect_ledger):
                    raise DurableJobTransitionError(
                        "approval-held job retains an unresolved external effect; reconcile before resume"
                    )
                from src.approval.repository import approval_repository

                durable_authority = _json_load(getattr(run, "declared_authority_json", None), {})
                durable_criterion_id = (
                    _text(durable_authority.get("criterion_id"))
                    if isinstance(durable_authority, Mapping)
                    else ""
                ) or None
                approval_request_record = await approval_repository.consume_approved_for_resume(
                    db=db,
                    approval_id=approval_resume_record["approval_id"],
                    owner_operator_session_id=approval_resume_record["operator_session_id"],
                    operator_principal_id=approval_resume_record["operator_principal_id"],
                    job_id=job_id,
                    owner_kind=approval_resume_record["owner_kind"],
                    owner_principal_id=approval_resume_record["owner_principal_id"],
                    service_id=approval_resume_record["service_id"],
                    approval_owner_principal_id=approval_resume_record["operator_principal_id"],
                    authority_digest=approval_resume_record["authority_digest"],
                    goal_id=approval_resume_record["goal_id"],
                    goal_revision=approval_resume_record["goal_revision"],
                    plan_revision=approval_resume_record["plan_revision"],
                    capability_version=approval_resume_record["capability_version"],
                    budget_digest=approval_resume_record["budget_digest"],
                    expires_at=approval_resume_record["expires_at"],
                    # The approval row is owned by the authenticated
                    # operator's conversation.  Service-owned runs carry a
                    # different execution session, so lookup must use the
                    # explicit approval owner session while the immutable
                    # execution binding remains in the row details.
                    session_id=approval_resume_record["operator_session_id"],
                    conversation_id=approval_resume_record["operator_session_id"],
                    criterion_id=durable_criterion_id,
                    candidate_id=getattr(run, "candidate_id", None),
                )
                if approval_request_record is None and _text(getattr(run, "session_id", None)) != _text(
                    approval_resume_record["operator_session_id"]
                ):
                    # Generic durable workflows historically stored the
                    # approval row under the execution session while keeping
                    # the authenticated approver in ``operator_session_id``.
                    # Native service-owned workflows use the approver's
                    # session for the row itself. Preserve both layouts while
                    # requiring the same owner, operator, authority, and
                    # durable binding checks in either path.
                    approval_request_record = await approval_repository.consume_approved_for_resume(
                        db=db,
                        approval_id=approval_resume_record["approval_id"],
                        owner_operator_session_id=approval_resume_record["operator_session_id"],
                        operator_principal_id=approval_resume_record["operator_principal_id"],
                        job_id=job_id,
                        owner_kind=approval_resume_record["owner_kind"],
                        owner_principal_id=approval_resume_record["owner_principal_id"],
                        service_id=approval_resume_record["service_id"],
                        # Legacy generic rows use the durable service owner in
                        # the ApprovalRequest owner column; the interactive
                        # operator remains bound by its dedicated detail and
                        # operator-session fields.
                        approval_owner_principal_id=None,
                        authority_digest=approval_resume_record["authority_digest"],
                        goal_id=approval_resume_record["goal_id"],
                        goal_revision=approval_resume_record["goal_revision"],
                        plan_revision=approval_resume_record["plan_revision"],
                        capability_version=approval_resume_record["capability_version"],
                        budget_digest=approval_resume_record["budget_digest"],
                        expires_at=approval_resume_record["expires_at"],
                        session_id=run.session_id,
                        conversation_id=getattr(run, "conversation_id", None) or run.session_id,
                        criterion_id=durable_criterion_id,
                        candidate_id=getattr(run, "candidate_id", None),
                    )
                if approval_request_record is None:
                    raise DurableJobTransitionError(
                        "approval resume requires the current authenticated ApprovalRequest"
                    )
                approval_resume_record["approval_request_status"] = approval_request_record.get("status")
                approval_resume_record["approval_request_fingerprint"] = approval_request_record.get(
                    "fingerprint"
                )
            if current == "failed" and to_status == "queued":
                raise DurableJobTransitionError(
                    "failed jobs require explicit retry with reconciliation"
                )
            if current == "failed" and to_status == "cancelled":
                try:
                    effect_ledger = _effect_ledger_or_raise(run.effect_receipts_json)
                except DurableJobTransitionError:
                    to_status = "unknown_external_effect"
                    reason = reason or "malformed_effect_history_requires_reconciliation"
                if effect_ledger is not None and _job_has_unsafe_effects(effect_ledger):
                    to_status, recovery_reason = _effect_recovery_state(effect_ledger)
                    reason = reason or f"{recovery_reason}_pending_before_transition"
            if current == "running" and (owner is None or fencing_token is None):
                raise DurableJobLeaseError(
                    "active jobs require owner and fencing token for every transition"
                )
            if current in {"accepted", "queued", "paused", "blocked"} and to_status in {
                "queued",
                "running",
                "succeeded",
                "cancelled",
            }:
                try:
                    effect_ledger = _effect_ledger_or_raise(run.effect_receipts_json)
                except DurableJobTransitionError:
                    if to_status == "cancelled" and current != "blocked":
                        to_status = "blocked"
                        reason = "malformed_effect_history_requires_reconciliation"
                    else:
                        raise
                if effect_ledger is not None and _job_has_unsafe_effects(effect_ledger):
                    if to_status in {"queued", "running", "succeeded"}:
                        raise DurableJobTransitionError(
                            "unresolved external effect requires exact readback or cost settlement"
                        )
                    if to_status == "cancelled":
                        to_status, recovery_reason = _effect_recovery_state(effect_ledger)
                        reason = reason or f"{recovery_reason}_pending_before_transition"
            if to_status not in DURABLE_JOB_TRANSITIONS.get(current, frozenset()):
                raise DurableJobTransitionError(f"illegal durable job transition {current} -> {to_status}")
            self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            if current == "running" and to_status in {
                "failed",
                "cancelled",
                "degraded",
                "succeeded",
            }:
                try:
                    effect_ledger = _effect_ledger_or_raise(run.effect_receipts_json)
                except DurableJobTransitionError:
                    if to_status in {"succeeded", "degraded"}:
                        raise
                    to_status = "blocked"
                    reason = "malformed_effect_history_requires_reconciliation"
                if effect_ledger is not None and _job_has_unsafe_effects(effect_ledger):
                    if to_status == "cancelled":
                        to_status, recovery_reason = _effect_recovery_state(effect_ledger)
                        reason = reason or f"{recovery_reason}_pending_before_transition"
            if to_status in {"succeeded", "degraded"}:
                if run.job_kind in {"forgejo_issue_title_v1", "forgejo_form_transaction_v1", "inference.near-text.v1", "browser_interact_v2", "goal_public_discovery_v1"} and terminal_authority_check is None:
                    raise DurableJobTransitionError("Forgejo terminalization requires its fixed native authority callback")
                if run.job_kind == "guardian_opportunity_assess" and terminal_authority_check is None:
                    raise DurableJobTransitionError("Opportunity terminalization requires its fixed native authority callback")
                if _deadline_expired(run):
                    raise DurableJobTransitionError("job deadline has expired")
                effect_ledger = effect_ledger or _effect_ledger_or_raise(run.effect_receipts_json)
                if _job_has_unsafe_effects(effect_ledger):
                    raise DurableJobTransitionError(
                        "cannot mark durable job terminal: unresolved external effect"
                    )
                if not _verified_readback_exists(effect_ledger):
                    raise DurableJobTransitionError(
                        "cannot mark durable job terminal: verified capability readback is required"
                    )
                if terminal_authority_check is not None:
                    await terminal_authority_check(db, run)
            now = _utc_now()
            values: dict[str, Any] = {
                "status": to_status,
                "updated_at": now,
                "heartbeat_at": now,
                "revision": WorkflowRunState.revision + 1,
                "failure_reason": reason if to_status in {
                    "blocked",
                    "failed",
                    *UNCERTAIN_EXTERNAL_EFFECT_STATUSES,
                } else None,
                "finished_at": now if to_status in DURABLE_JOB_TERMINAL_STATUSES or to_status == "failed" else None,
            }
            if (to_status == "paused" and run.job_kind == "agent.task.v1"
                and reason == "general_task_approval_required"):
                # This precontact wait is not an ordinary operator pause.
                # Retain its reason so generic resume cannot erase approval.
                values["failure_reason"] = reason
            if to_status == "paused" and run.job_kind in {"research_dossier", "readonly_research_child"}:
                from src.work_board.research_contracts import WAIT_SOURCES, WAIT_CHILDREN, PROMPT_READY
                permitted = {WAIT_SOURCES, WAIT_CHILDREN} if run.job_kind == "research_dossier" else {PROMPT_READY}
                checkpoint_id = "research:phase" if run.job_kind == "research_dossier" else "research:prompt-ready"
                matches = [item.get("payload") for item in _json_load(run.checkpoint_receipts_json, [])
                    if item.get("checkpoint_id") == checkpoint_id]
                if reason not in permitted or len(matches) != 1 or not isinstance(matches[0], dict):
                    raise DurableJobTransitionError("research pause requires its exact typed checkpoint")
                if run.job_kind == "research_dossier" and matches[0].get("phase") != reason:
                    raise DurableJobTransitionError("research pause phase differs from its checkpoint")
                values["failure_reason"] = reason
            if to_status in {
                "queued",
                "awaiting_approval",
                "paused",
                "blocked",
                "unknown_external_effect",
                "cost_liability",
                "failed",
                "degraded",
                "succeeded",
                "cancelled",
            }:
                values["lease_owner"] = None
                values["lease_expires_at"] = None
            if result is not None:
                values["result_digest"] = _digest(result)
                values["result_summary"] = _text(result_summary, "result recorded")
            elif result_summary is not None:
                values["result_summary"] = _text(result_summary)
            if approval_resume_record is not None:
                values["effect_receipts_json"] = _canonical(
                    _job_effect_ledger(run, [*(effect_ledger or []), approval_resume_record])
                )
            if _repository_uncertainty_witness is not None or (to_status == "unknown_external_effect"
                    and reason in {"repository_callback_closure_unproven", "repository_process_closure_unproven"}):
                from src.workflows.repo_repair_stop import append_repository_uncertainty_in_writer
                await append_repository_uncertainty_in_writer(db, self, run,
                    witness=_repository_uncertainty_witness, to_status=to_status, reason=reason,
                    result=result, values=values)
            conditions = [col(WorkflowRunState.run_identity) == job_id, col(WorkflowRunState.status) == current]
            conditions.append(col(WorkflowRunState.revision) == current_revision)
            if owner is not None:
                conditions.extend(
                    (
                        col(WorkflowRunState.lease_owner) == owner,
                        col(WorkflowRunState.lease_expires_at) > now,
                    )
                )
            if fencing_token is not None:
                conditions.append(col(WorkflowRunState.fencing_token) == fencing_token)
            elif expected_fencing_token is not None:
                conditions.append(col(WorkflowRunState.fencing_token) == expected_fence)
            else:
                conditions.extend(
                    (
                        col(WorkflowRunState.lease_owner).is_(None),
                        col(WorkflowRunState.lease_expires_at).is_(None),
                    )
                )
            if to_status not in {"failed", "cancelled"}:
                await _verify_native_child_sql_scope(db, run)
                _append_parent_fence_condition(conditions, run, now=now)
            if queue_authority_check is not None and to_status == "queued":
                # A capability's own admission of the queued attempt (#1333), in this
                # serialized writer after its last await: a refusal rolls the
                # transition back and leaves the job exactly as it was.
                await queue_authority_check(db, run)
            result_update = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(**values)
            )
            if not _rowcount_is_one(result_update):
                raise DurableJobLeaseError("durable job changed or lease fencing token is stale")
            refreshed = await self._fetch(db, job_id)
            receipt: dict[str, Any] = {
                "kind": "transition",
                "status": "recorded",
                "from": current,
                "to": to_status,
                "reason": _text(reason) or None,
                "fencing_token": refreshed.fencing_token,
                "revision": _revision(refreshed),
                "operator_visible": True,
            }
            if approval_request_record is not None:
                # The native bounded runner needs the short-lived repository
                # binding issued by the same approval CAS.  Keep it in the
                # in-process transition receipt; the durable effect ledger
                # stores only the redacted approval-resume record.
                receipt["approval_binding"] = approval_request_record
            db.expunge(refreshed)
            return _serialize(refreshed, receipt=receipt)

    async def queue_job(self, job_id: str, **kwargs: Any) -> dict[str, Any]:
        return await self.transition_job(job_id, "queued", **kwargs)

    async def cancel_job(
        self,
        job_id: str,
        *,
        owner: str | None = None,
        fencing_token: int | None = None,
        expected_revision: int | None = None,
        reason: str = "operator_cancelled",
        cancellation_authority_check: Callable[[Any, Any], Awaitable[None]] | None = None,
        result: Any = None,
        result_summary: str | None = None,
    ) -> dict[str, Any]:
        return await self.transition_job(
            job_id,
            "cancelled",
            owner=owner,
            fencing_token=fencing_token,
            expected_revision=expected_revision,
            reason=reason,
            cancellation_authority_check=cancellation_authority_check,
            result=result,
            result_summary=result_summary,
        )

    async def cancel_job_tree(
        self,
        root_job_id: str,
        *,
        reason: str = "operator_cancelled",
    ) -> list[dict[str, Any]]:
        """Cancel a durable root and its persisted descendants safely.

        Descendants are cancelled before their parent so a child cannot keep
        running after the board has requested cancellation. Each transition
        goes through the existing lease/revision/fencing CAS; unresolved
        external effects remain in their authoritative unknown state and are
        returned for operator reconciliation.
        """

        root_job_id = _text(root_job_id)
        if not root_job_id:
            raise DurableJobNotFound("<empty>")
        async with self._session() as db:
            # Current admissions share ``root_run_identity``.  Older durable
            # rows can still be active with a self-root, however, so walk the
            # persisted parent links as a bounded frontier as well.  The
            # parent link is the exact tree edge; a different root's rows do
            # not enter this set merely because their root identity is close
            # in text or ordering.
            runs_by_id: dict[str, WorkflowRunState] = {}
            frontier = {root_job_id}
            while frontier:
                result = await db.execute(
                    select(WorkflowRunState).where(
                        or_(
                            col(WorkflowRunState.run_identity).in_(frontier),
                            col(WorkflowRunState.root_run_identity).in_(frontier),
                            col(WorkflowRunState.parent_run_identity).in_(frontier),
                        )
                    )
                )
                next_frontier: set[str] = set()
                for run in result.scalars().all():
                    run_identity = _text(run.run_identity)
                    if not run_identity or run_identity in runs_by_id:
                        continue
                    runs_by_id[run_identity] = run
                    next_frontier.add(run_identity)
                frontier = next_frontier
            runs = list(runs_by_id.values())
        if not runs:
            raise DurableJobNotFound(root_job_id)

        # Use the live parent links to order legacy rows whose persisted
        # branch_depth was never populated.  Falling back to the durable depth
        # keeps a row with incomplete legacy ancestry cancellable while still
        # making descendants precede their parent whenever the edge is known.
        def _tree_depth(run: WorkflowRunState) -> int:
            current_id = _text(run.run_identity)
            depth = 0
            visited: set[str] = set()
            while current_id and current_id != root_job_id:
                if current_id in visited:
                    break
                visited.add(current_id)
                current = runs_by_id.get(current_id)
                parent_id = _text(getattr(current, "parent_run_identity", None)) if current else ""
                if not parent_id or parent_id not in runs_by_id:
                    break
                depth += 1
                current_id = parent_id
            if depth:
                return depth
            return max(0, int(getattr(run, "branch_depth", 0) or 0))

        runs.sort(
            key=lambda run: (
                _tree_depth(run),
                0 if run.run_identity == root_job_id else 1,
            ),
            reverse=True,
        )
        receipts: list[dict[str, Any]] = []
        for run in runs:
            current = await self.get_job(run.run_identity)
            if not isinstance(current, Mapping):
                continue
            status = _text(current.get("status"))
            if current.get("github_capacity_closure"):
                receipts.append(dict(current))
                continue
            if status in DURABLE_JOB_TERMINAL_STATUSES:
                receipts.append(dict(current))
                continue
            # An unresolved effect cannot be converted into a successful
            # cancellation claim. The normal transition classifier preserves
            # the unknown/cost state for running jobs; skip already-unknown
            # rows so no caller can erase their liability.
            if status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES:
                receipts.append(dict(current))
                continue
            lease = current.get("lease") if isinstance(current.get("lease"), Mapping) else {}
            kwargs: dict[str, Any] = {
                "expected_revision": current.get("revision"),
                "reason": reason,
            }
            if status == "running":
                assert isinstance(lease, Mapping)
                owner = _text(lease.get("owner"))
                fence = lease.get("fencing_token")
                if not owner or fence is None:
                    receipts.append(dict(current))
                    continue
                kwargs.update(owner=owner, fencing_token=int(fence))
            cancelled: dict[str, Any] | None
            try:
                cancelled = await self.cancel_job(run.run_identity, **kwargs)
            except DurableJobError:
                # A concurrent worker/recovery pass won the CAS. Re-read the
                # durable projection and report that authoritative outcome.
                cancelled = await self.get_job(run.run_identity)
            if isinstance(cancelled, Mapping):
                receipts.append(dict(cancelled))
        return receipts

    async def pause_general_task_for_approval(self, **bindings):
        """Commit the exact native no-contact wait in one canonical writer."""
        from src.work_board.general_task_approval import publish_approval_wait
        return await publish_approval_wait(self, **bindings)

    async def pause_job(
        self,
        job_id: str,
        *,
        owner: str,
        fencing_token: int,
        reason: str = "operator_paused",
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Pause a leased job through the canonical transition/CAS path."""
        return await self.transition_job(
            job_id,
            "paused",
            owner=owner,
            fencing_token=fencing_token,
            reason=reason,
            expected_revision=expected_revision,
        )

    async def resume_job(
        self,
        job_id: str,
        *,
        owner: str | None = None,
        fencing_token: int | None = None,
        expected_revision: int | None = None,
        reason: str = "operator_resumed",
    ) -> dict[str, Any]:
        """Resume a paused/approval-held job into the bounded queue."""
        return await self.transition_job(
            job_id,
            "queued",
            owner=owner,
            fencing_token=fencing_token,
            expected_revision=expected_revision,
            reason=reason,
        )

    async def resume_approved_job(
        self,
        job_id: str,
        *,
        approval_receipt: Mapping[str, Any],
        approval_id: str,
        authority_digest: str,
        goal_id: str | None,
        goal_revision: int | None,
        plan_revision: int | None,
        capability_version: str,
        owner_kind: str,
        owner_principal_id: str,
        service_id: str | None,
        budget_microusd: int | None,
        budget_digest: str,
        operator_principal_id: str,
        operator_session_id: str,
        expires_at: float,
        expected_revision: int | None = None,
        reason: str = "operator_approval_resumed",
        _repository_publication_witness=None,
        queue_authority_check: Callable[[Any, Any], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Resume approval-held work through the current authority binding.

        ``queue_authority_check`` (#1335) is a capability's own admission of the
        resumed attempt: it runs inside the transition writer that consumes the
        approval, so a refusal rolls the consumption back with the transition.

        ``resume_job`` deliberately has no approval capability.  Callers must
        use this typed seam with a fresh authenticated approval receipt.  All
        immutable owner, authority, goal/plan, and budget fields are explicit
        so an adapter cannot accidentally resume from a stale projection.
        """
        if not isinstance(approval_receipt, Mapping):
            raise DurableJobTransitionError("approval resume requires a typed approval receipt")
        current = await self.get_job(job_id)
        if current is not None and current.get("status") != "awaiting_approval":
            # Check the one-shot approval capability before the generic CAS
            # state error.  A replay after a successful resume must make the
            # consumed ApprovalRequest visible to the operator rather than
            # looking like an unexplained revision race.
            raise DurableJobTransitionError(
                "approval resume requires the current authenticated ApprovalRequest"
            )
        receipt_fields = dict(approval_receipt)
        if _text(receipt_fields.get("status")) != "approved" or receipt_fields.get("authenticated") is not True:
            raise DurableJobTransitionError(
                "approval resume requires a current authenticated approval"
            )
        if receipt_fields.get("revoked") is True:
            raise DurableJobTransitionError("approval resume approval has been revoked")
        if any(
            field_name in receipt_fields and receipt_fields[field_name] != expected
            for field_name, expected in {
                "approval_id": approval_id,
                "authority_digest": authority_digest,
                "goal_id": goal_id,
                "goal_revision": goal_revision,
                "plan_revision": plan_revision,
                "capability_version": capability_version,
                "owner_kind": owner_kind,
                "owner_principal_id": owner_principal_id,
                "service_id": service_id,
                "budget_microusd": budget_microusd,
                "budget_digest": budget_digest,
                "operator_principal_id": operator_principal_id,
                "operator_session_id": operator_session_id,
                "expires_at": expires_at,
            }.items()
        ):
            raise DurableJobTransitionError("approval resume receipt does not match its explicit binding")
        approval_resume_receipt = {
            **receipt_fields,
            "status": receipt_fields.get("status"),
            "authenticated": receipt_fields.get("authenticated"),
            "operator_principal_id": operator_principal_id,
            "operator_session_id": operator_session_id,
            "owner_kind": owner_kind,
            "owner_principal_id": owner_principal_id,
            "service_id": service_id,
            "approval_id": approval_id,
            "authority_digest": authority_digest,
            "goal_id": goal_id,
            "goal_revision": goal_revision,
            "plan_revision": plan_revision,
            "capability_version": capability_version,
            "budget_microusd": budget_microusd,
            "budget_digest": budget_digest,
            "expires_at": expires_at,
        }
        return await self.transition_job(
            job_id,
            "queued",
            expected_state="awaiting_approval",
            expected_revision=expected_revision,
            reason=reason,
            approval_resume_receipt=approval_resume_receipt,
            _repository_publication_witness=_repository_publication_witness,
            queue_authority_check=queue_authority_check,
        )

    async def revoke_job(
        self,
        job_id: str,
        *,
        owner: str | None = None,
        fencing_token: int | None = None,
        expected_revision: int | None = None,
        reason: str = "operator_revoked",
    ) -> dict[str, Any]:
        """Use the terminal cancellation transition for an authority revoke."""
        return await self.transition_job(
            job_id,
            "cancelled",
            owner=owner,
            fencing_token=fencing_token,
            expected_revision=expected_revision,
            reason=reason,
        )

    async def fail_unclaimed_job(
        self,
        job_id: str,
        *,
        owner_principal_id: str,
        service_id: str,
        reason: str,
        result_summary: str | None = None,
    ) -> dict[str, Any]:
        """Fail an admitted job before lease acquisition with an atomic owner fence.

        Admission and queue failures happen before a runner lease exists. This
        narrow path is still conditional on the authenticated service owner and
        accepted/queued status, so a competing claim or authority change wins
        the race instead of being overwritten by an ownerless transition.
        """
        _validate_owner_fields(
            owner_kind="service",
            owner_principal_id=owner_principal_id,
            service_id=service_id,
        )
        async with self._session() as db:
            now = _utc_now()
            current = await self._fetch(db, job_id)
            expected_revision = _revision(current)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.status).in_(("accepted", "queued")),
                    col(WorkflowRunState.revision) == expected_revision,
                    col(WorkflowRunState.owner_kind) == "service",
                    col(WorkflowRunState.owner_principal_id) == owner_principal_id,
                    col(WorkflowRunState.service_id) == service_id,
                )
                .values(
                    status="failed",
                    failure_reason=_text(reason, "unclaimed_job_failed"),
                    result_summary=result_summary,
                    updated_at=now,
                    heartbeat_at=now,
                    finished_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                current = await self._fetch(db, job_id)
                db.expunge(current)
                return _serialize(
                    current,
                    receipt={
                        "kind": "unclaimed_failure",
                        "status": "not_recorded",
                        "reason": "job_changed_before_owner_fence",
                        "operator_visible": True,
                    },
                )
            failed = await self._fetch(db, job_id)
            receipt = {
                "kind": "unclaimed_failure",
                "status": "recorded",
                "reason": _text(reason, "unclaimed_job_failed"),
                "owner_principal_id": owner_principal_id,
                "service_id": service_id,
                "operator_visible": True,
            }
            db.expunge(failed)
            return _serialize(failed, receipt=receipt)

    async def _dependency_outcome(
        self,
        db: Any,
        run: WorkflowRunState,
    ) -> tuple[str, str | None, str | None, str | None]:
        """Classify dependencies before a runner lease is admitted.

        A successful dependency is satisfied.  A missing/failed/cancelled
        dependency makes the child permanently ineligible for this attempt;
        an uncertain dependency needs reconciliation first; all other live
        states remain pending.  The caller performs the state change with its
        own revision/fence CAS.
        """
        dependencies = _dependency_ids(run)
        if not dependencies:
            return "ready", None, None, None
        result = await db.execute(
            select(WorkflowRunState).where(col(WorkflowRunState.run_identity).in_(dependencies))
        )
        by_id = {item.run_identity: item for item in result.scalars().all()}
        for dependency_id in dependencies:
            dependency = by_id.get(dependency_id)
            if dependency is None:
                return "failed", "dependency_missing", dependency_id, None
            dependency_status = _text(dependency.status)
            if dependency_status in {"succeeded", "completed"}:
                continue
            if dependency_status in DEPENDENCY_FAILURE_STATUSES:
                return "failed", "dependency_failed", dependency_id, dependency_status
            if dependency_status in DEPENDENCY_UNRESOLVED_STATUSES:
                return "blocked", "dependency_requires_reconciliation", dependency_id, dependency_status
            return "pending", "dependency_pending", dependency_id, dependency_status
        return "ready", None, None, None

    async def claim_job(
        self,
        job_id: str,
        *,
        owner: str,
        lease_seconds: int = 300,
        expected_state: str = "queued",
        expected_revision: int | None = None,
        expected_fencing_token: int | None = None,
        continue_existing_attempt: bool = False,
        claim_authority_check=None,
        opportunity_preference_witness=None,
    ) -> dict[str, Any]:
        owner = _text(owner)
        if not owner:
            raise DurableJobLeaseError("owner is required to claim a job")
        if int(lease_seconds) <= 0:
            raise ValueError("lease_seconds must be positive")
        now = _utc_now()
        if expected_state != "queued":
            raise DurableJobTransitionError("durable job claims require the queued state")
        async with self._session() as db:
            from src.memory.evidence_dependencies import stage_run_dependencies, recheck_run_dependencies
            preflight_run = await self._fetch(db, job_id)
            if preflight_run.job_kind == "audio_transcription_v1":
                raise DurableJobLeaseError("audio_paired_writer_required")
            if preflight_run.job_kind in {"forgejo_issue_title_v1", "forgejo_form_transaction_v1", "inference.near-text.v1", "browser_interact_v2", "goal_public_discovery_v1"} and claim_authority_check is None:
                raise DurableJobLeaseError("Forgejo claims require the fixed native authority callback")
            if preflight_run.job_kind == "guardian_opportunity_assess" and claim_authority_check is None:
                raise DurableJobLeaseError("Opportunity claims require the fixed native authority callback")
            if str(preflight_run.status) in DURABLE_JOB_TERMINAL_STATUSES:
                await _assert_canonical_goal_fence(db, goal_id=preflight_run.goal_id,
                    goal_revision=preflight_run.goal_revision, owner_kind=preflight_run.owner_kind,
                    owner_principal_id=preflight_run.owner_principal_id, session_id=preflight_run.session_id,
                    authority=preflight_run.declared_authority_json)
                db.expunge(preflight_run)
                return _serialize(preflight_run, receipt={'kind': 'claim', 'status': 'terminal_noop'})
            dependency_guard = preflight_run.job_kind in {'browser_public_task',
                'work.evidence-dossier.v1', 'work.local-evidence-report.v1'}
            preference_guard = preflight_run.job_kind == "memory.opportunity-preference.v1"
            staged_dependencies = await stage_run_dependencies(db, preflight_run) if dependency_guard else None
            native_claim = preflight_run.job_kind == "general_task_native_tool_v1"
            from src.workflows.general_task_guard import stage_native_journal
            if not native_claim or (not continue_existing_attempt
                and preflight_run.attempt_count == 0 and preflight_run.fencing_token == 0):
                await stage_native_journal(db, preflight_run)
            await db.rollback()
            if (claim_authority_check is not None or dependency_guard or preference_guard
                or native_claim):
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, job_id)
            if preference_guard:
                from src.work_board.opportunity_preference_native import recheck_native
                await recheck_native(db,run,witness=opportunity_preference_witness)
                if run.attempt_count >= 1 or run.max_attempts != 1:
                    raise DurableJobLeaseError("the original recommendation attempt is exhausted")
            if run.job_kind == "general_task_native_tool_v1":
                from src.workflows.general_task_guard import assert_general_task_child_phase_current
                if continue_existing_attempt or run.attempt_count != 0 or run.fencing_token != 0:
                    raise DurableJobLeaseError("the original general task native claim is exhausted")
                await assert_general_task_child_phase_current(db, run)
                from src.workflows.general_task_guard import child_binding, _current_original_sql
                from src.work_board.channel_capture import check_current_captured_task_source
                from src.work_board.contracts import WorkBoardOwner
                _parent, task, _attempt, _manifest = await _current_original_sql(self, db, child_binding(run).parent_job_id)
                await check_current_captured_task_source(db,
                    WorkBoardOwner(principal_id=task.owner_principal_id, session_id=task.owner_session_id), task)
                if json.loads(run.arguments_json).get("tool_id") == "document_build":
                    from src.work_board.document_build_native import validate_claim
                    validate_claim(self, run, claim_authority_check)
            if dependency_guard:
                await recheck_run_dependencies(db, run, staged_dependencies)
            if claim_authority_check is not None:
                if run.job_kind == "work_board_proposal":
                    from src.guardian.opportunity_plans import assert_linked_plan_native
                    await assert_linked_plan_native(db, run)
                elif run.job_kind == "general_task_native_tool_v1":
                    from src.work_board.document_build_native import validate_claim
                    validate_claim(self, run, claim_authority_check)
                elif run.job_kind not in {"readonly_research_child", "document_invoice_compare_v1", "local_authored_json", "forgejo_issue_title_v1", "forgejo_form_transaction_v1", "guardian_opportunity_assess", "inference.near-text.v1", "browser_interact_v2", "goal_public_discovery_v1"}:
                    raise DurableJobLeaseError("phase-bound claims require a fixed native capability")
                await claim_authority_check(db, run)
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(run, "goal_id", None),
                goal_revision=getattr(run, "goal_revision", None),
                owner_kind=_text(getattr(run, "owner_kind", None)),
                owner_principal_id=getattr(run, "owner_principal_id", None),
                session_id=getattr(run, "session_id", None),
                authority=getattr(run, "declared_authority_json", None),
            )
            if run.status in DURABLE_JOB_TERMINAL_STATUSES:
                db.expunge(run)
                return _serialize(run, receipt={"kind": "claim", "status": "terminal_noop"})
            if run.status != expected_state:
                raise DurableJobTransitionError(
                    f"only {expected_state} jobs may be claimed (current={run.status})"
                )
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            expected_fence = (
                int(expected_fencing_token)
                if expected_fencing_token is not None
                else int(run.fencing_token or 0)
            )
            if int(run.fencing_token or 0) != expected_fence:
                raise DurableJobLeaseError("durable job fencing token is stale")
            try:
                persisted_deadline = _as_utc(run.deadline_at)
            except ValueError as exc:
                raise DurableJobTransitionError("job deadline metadata is malformed") from exc
            if persisted_deadline and persisted_deadline <= now:
                deadline_conditions = [
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.status) == expected_state,
                    col(WorkflowRunState.revision) == current_revision,
                    col(WorkflowRunState.fencing_token) == expected_fence,
                    or_(
                        col(WorkflowRunState.lease_owner).is_(None),
                        col(WorkflowRunState.lease_expires_at) <= now,
                    ),
                ]
                await _verify_native_child_sql_scope(db, run)
                _append_parent_fence_condition(deadline_conditions, run, now=now)
                expired = await db.execute(
                    update(WorkflowRunState)
                    .execution_options(synchronize_session=False)
                    .where(*deadline_conditions)
                    .values(
                        status="failed",
                        failure_reason="deadline_expired",
                        lease_owner=None,
                        lease_expires_at=None,
                        updated_at=now,
                        heartbeat_at=now,
                        finished_at=now,
                        revision=WorkflowRunState.revision + 1,
                    )
                )
                if not _rowcount_is_one(expired):
                    raise DurableJobLeaseError("job changed before deadline transition")
                failed = await self._fetch(db, job_id)
                db.expunge(failed)
                return _serialize(
                    failed,
                    receipt={
                        "kind": "claim",
                        "status": "failed",
                        "reason": "deadline_expired",
                        "revision": _revision(failed),
                        "operator_visible": True,
                    },
                )
            expires = now + timedelta(seconds=int(lease_seconds))
            if persisted_deadline is not None and expires > persisted_deadline:
                expires = persisted_deadline
            try:
                effect_ledger = _effect_ledger_or_raise(run.effect_receipts_json)
            except DurableJobTransitionError:
                malformed_conditions = [
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.status) == expected_state,
                    col(WorkflowRunState.revision) == current_revision,
                    col(WorkflowRunState.fencing_token) == expected_fence,
                    or_(col(WorkflowRunState.lease_expires_at).is_(None), col(WorkflowRunState.lease_expires_at) <= now),
                ]
                await _verify_native_child_sql_scope(db, run)
                _append_parent_fence_condition(malformed_conditions, run, now=now)
                malformed = await db.execute(
                    update(WorkflowRunState)
                    .execution_options(synchronize_session=False)
                    .where(*malformed_conditions)
                    .values(
                        status="blocked",
                        failure_reason="malformed_effect_history_requires_reconciliation",
                        lease_owner=None,
                        lease_expires_at=None,
                        updated_at=now,
                        heartbeat_at=now,
                        finished_at=None,
                        revision=WorkflowRunState.revision + 1,
                    )
                )
                if not _rowcount_is_one(malformed):
                    raise DurableJobLeaseError("job changed before malformed effect history was blocked")
                blocked_job = await self._fetch(db, job_id)
                db.expunge(blocked_job)
                return _serialize(
                    blocked_job,
                    receipt={
                        "kind": "claim",
                        "status": "blocked",
                        "reason": "malformed_effect_history_requires_reconciliation",
                        "revision": _revision(blocked_job),
                        "operator_visible": True,
                    },
                )
            research_resume = False
            if (run.job_kind == "readonly_research_child" and continue_existing_attempt
                and claim_authority_check is not None):
                from src.work_board.research_control import precontact_intent_reusable
                research_resume = await precontact_intent_reusable(self, db, run, effect_ledger)
            if _job_has_unsafe_effects(effect_ledger) and not research_resume:
                recovery_status, recovery_reason = _effect_recovery_state(effect_ledger)
                recovery_reason = f"queued_{recovery_reason}_requires_reconciliation"
                recovery_conditions = [
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.status) == expected_state,
                    col(WorkflowRunState.revision) == current_revision,
                    col(WorkflowRunState.fencing_token) == expected_fence,
                    or_(col(WorkflowRunState.lease_owner).is_(None), col(WorkflowRunState.lease_expires_at) <= now),
                ]
                await _verify_native_child_sql_scope(db, run)
                _append_parent_fence_condition(recovery_conditions, run, now=now)
                recovered = await db.execute(
                    update(WorkflowRunState)
                    .execution_options(synchronize_session=False)
                    .where(*recovery_conditions)
                    .values(
                        status=recovery_status,
                        failure_reason=recovery_reason,
                        lease_owner=None,
                        lease_expires_at=None,
                        updated_at=now,
                        heartbeat_at=now,
                        finished_at=None,
                        revision=WorkflowRunState.revision + 1,
                    )
                )
                if not _rowcount_is_one(recovered):
                    raise DurableJobLeaseError("job changed before unresolved effect recovery")
                recovered_job = await self._fetch(db, job_id)
                receipt = {
                    "kind": "claim",
                    "status": "blocked",
                    "reason": recovery_reason,
                    "recovery_state": recovery_status,
                    "revision": _revision(recovered_job),
                    "operator_action": "reconcile_external_effect_before_claim_or_retry",
                    "operator_visible": True,
                }
                db.expunge(recovered_job)
                return _serialize(recovered_job, receipt=receipt)
            dependency_state, dependency_reason, dependency_id, dependency_status = await self._dependency_outcome(
                db, run
            )
            if dependency_state == "failed":
                dependency_failure_conditions = [
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.status) == expected_state,
                    col(WorkflowRunState.revision) == current_revision,
                    col(WorkflowRunState.fencing_token) == expected_fence,
                    or_(
                        col(WorkflowRunState.lease_owner).is_(None),
                        col(WorkflowRunState.lease_expires_at) <= now,
                    ),
                ]
                await _verify_native_child_sql_scope(db, run)
                _append_parent_fence_condition(dependency_failure_conditions, run, now=now)
                failed = await db.execute(
                    update(WorkflowRunState)
                    .execution_options(synchronize_session=False)
                    .where(*dependency_failure_conditions)
                    .values(
                        status="failed",
                        failure_reason=dependency_reason,
                        lease_owner=None,
                        lease_expires_at=None,
                        updated_at=now,
                        heartbeat_at=now,
                        finished_at=now,
                        revision=WorkflowRunState.revision + 1,
                    )
                )
                if not _rowcount_is_one(failed):
                    raise DurableJobLeaseError("job changed before dependency failure transition")
                failed_job = await self._fetch(db, job_id)
                receipt = {
                    "kind": "claim",
                    "status": "failed",
                    "reason": dependency_reason,
                    "dependency_id": dependency_id,
                    "dependency_status": dependency_status,
                    "revision": _revision(failed_job),
                    "operator_visible": True,
                }
                db.expunge(failed_job)
                return _serialize(failed_job, receipt=receipt)
            if dependency_state == "blocked":
                dependency_block_conditions = [
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.status) == expected_state,
                    col(WorkflowRunState.revision) == current_revision,
                    col(WorkflowRunState.fencing_token) == expected_fence,
                    or_(
                        col(WorkflowRunState.lease_owner).is_(None),
                        col(WorkflowRunState.lease_expires_at) <= now,
                    ),
                ]
                await _verify_native_child_sql_scope(db, run)
                _append_parent_fence_condition(dependency_block_conditions, run, now=now)
                blocked = await db.execute(
                    update(WorkflowRunState)
                    .execution_options(synchronize_session=False)
                    .where(*dependency_block_conditions)
                    .values(
                        status="blocked",
                        failure_reason=dependency_reason,
                        lease_owner=None,
                        lease_expires_at=None,
                        updated_at=now,
                        heartbeat_at=now,
                        finished_at=None,
                        revision=WorkflowRunState.revision + 1,
                    )
                )
                if not _rowcount_is_one(blocked):
                    raise DurableJobLeaseError("job changed before dependency recovery block")
                blocked_job = await self._fetch(db, job_id)
                receipt = {
                    "kind": "claim",
                    "status": "blocked",
                    "reason": dependency_reason,
                    "dependency_id": dependency_id,
                    "dependency_status": dependency_status,
                    "revision": _revision(blocked_job),
                    "operator_visible": True,
                }
                db.expunge(blocked_job)
                return _serialize(blocked_job, receipt=receipt)
            if dependency_state == "pending":
                db.expunge(run)
                return _serialize(
                    run,
                    receipt={
                        "kind": "claim",
                        "status": "blocked",
                        "reason": dependency_reason,
                        "dependency_id": dependency_id,
                        "dependency_status": dependency_status,
                        "state_unchanged": True,
                        "operator_visible": True,
                    },
                )
            accounting_resume = False
            if run.attempt_count >= run.max_attempts and not continue_existing_attempt:
                accounting_resume = await self._accounting_resume_claim_allowed(db, run)
            if continue_existing_attempt:
                # An operator-approved pause is a continuation of the same
                # durable attempt.  It must reacquire a fresh execution lease
                # and fence while preserving the attempt budget; otherwise a
                # max_attempts=1 job would be consumed merely by crossing its
                # explicit review boundary.  Callers must prove that an
                # attempt already existed; a fresh queued row still uses the
                # normal claim path below.
                if int(run.attempt_count or 0) <= 0:
                    raise DurableJobTransitionError(
                        "existing-attempt continuation requires a prior claim"
                    )
                if int(run.attempt_count or 0) > int(run.max_attempts or 0):
                    raise DurableJobTransitionError("existing-attempt continuation exceeds attempt budget")
            elif run.attempt_count >= run.max_attempts and not accounting_resume:
                raise DurableJobTransitionError("attempt budget exhausted")
            conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == expected_state,
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.fencing_token) == expected_fence,
                or_(col(WorkflowRunState.lease_expires_at).is_(None), col(WorkflowRunState.lease_expires_at) <= now),
            ]
            await _verify_native_child_sql_scope(db, run)
            _append_parent_fence_condition(conditions, run, now=now)
            if (run.job_kind == "general_task_native_tool_v1" and not continue_existing_attempt
                    and not run.attempt_count):
                # #1331 admission: the MCP external-adapter seam decides a fresh MCP
                # step here, in this writer after its last await and before the claim.
                # A refusal (``MCPPreclaimHeld``) rolls back with the child queued and
                # untouched; an admitted step runs to the end.
                from src.runtime_plugins.external_adapters import hold_native_claim
                hold_native_claim(run)
                # #1327: the browser seam decides a fresh browse step the same way
                # (``BrowserPreclaimHeld``): refused with the child queued and untouched.
                from src.runtime_plugins.browser_seam import hold_native_claim as hold_browser_claim
                hold_browser_claim(run)
            if run.job_kind == "moltbook_private_home_v1" and not continue_existing_attempt:
                # #1327: a Moltbook private Home read is admitted by the browser seam at
                # its one-attempt claim, here as the writer's last step before the claim:
                # a refusal (``BrowserCapabilityUnavailable``) spends no attempt or lease.
                from src.runtime_plugins.browser_seam import require as require_browser_seam
                require_browser_seam()
            claim_values: dict[str, Any] = {
                "status": "running",
                "lease_owner": owner,
                "lease_expires_at": expires,
                "fencing_token": WorkflowRunState.fencing_token + 1,
                "revision": WorkflowRunState.revision + 1,
                "heartbeat_at": now,
                "updated_at": now,
            }
            if not continue_existing_attempt and not accounting_resume:
                claim_values["attempt_count"] = WorkflowRunState.attempt_count + 1
            result_update = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(**claim_values)
            )
            if not _rowcount_is_one(result_update):
                raise DurableJobLeaseError("job is currently owned by another active runner")
            claimed = await self._fetch(db, job_id)
            receipt = {
                "kind": "claim",
                "status": "claimed",
                "owner": owner,
                "fencing_token": claimed.fencing_token,
                "lease_expires_at": expires.isoformat(),
                "attempt": claimed.attempt_count,
                "revision": _revision(claimed),
                "operator_visible": True,
            }
            db.expunge(claimed)
            return _serialize(claimed, receipt=receipt)

    async def heartbeat_job(
        self,
        job_id: str,
        *,
        owner: str,
        fencing_token: int,
        lease_seconds: int | None = None,
        expected_state: str = "running",
        expected_revision: int | None = None,
        expected_fencing_token: int | None = None,
    ) -> dict[str, Any]:
        """Refresh a live lease with a row-level state/revision/fence CAS.

        The conditional update is the authority. A worker that lost its lease
        or raced a recovery write receives a lease error and cannot make the
        stale row look live again.
        """
        owner = _text(owner)
        if not owner or fencing_token is None:
            raise DurableJobLeaseError("owner and fencing token are required for heartbeat")
        if lease_seconds is not None and int(lease_seconds) <= 0:
            raise ValueError("lease_seconds must be positive")
        now = _utc_now()
        async with self._session() as db:
            run = await self._fetch(db, job_id)
            current_revision = _revision(run)
            if run.status != expected_state:
                raise DurableJobTransitionError(
                    f"heartbeat requires {expected_state} state (current={run.status})"
                )
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            expected_fence = (
                int(expected_fencing_token)
                if expected_fencing_token is not None
                else int(fencing_token)
            )
            if int(fencing_token) != expected_fence:
                raise DurableJobLeaseError("durable job fencing token is stale")
            if run.lease_owner != owner or int(run.fencing_token or 0) != expected_fence:
                raise DurableJobLeaseError("active owner lease and fencing token are required")
            try:
                persisted_expiry = _as_utc(run.lease_expires_at)
            except ValueError as exc:
                raise DurableJobLeaseError("job lease metadata is malformed") from exc
            if persisted_expiry is None or persisted_expiry <= now:
                raise DurableJobLeaseError("job lease has expired")
            if _deadline_expired(run, now=now):
                deadline_conditions = [
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.status) == expected_state,
                    col(WorkflowRunState.revision) == current_revision,
                    col(WorkflowRunState.lease_owner) == owner,
                    col(WorkflowRunState.fencing_token) == expected_fence,
                    col(WorkflowRunState.lease_expires_at) > now,
                ]
                await _verify_native_child_sql_scope(db, run)
                _append_parent_fence_condition(deadline_conditions, run, now=now)
                expired = await db.execute(
                    update(WorkflowRunState)
                    .execution_options(synchronize_session=False)
                    .where(*deadline_conditions)
                    .values(
                        status="failed",
                        failure_reason="deadline_expired",
                        lease_owner=None,
                        lease_expires_at=None,
                        finished_at=now,
                        updated_at=now,
                        heartbeat_at=now,
                        revision=WorkflowRunState.revision + 1,
                    )
                )
                if not _rowcount_is_one(expired):
                    raise DurableJobLeaseError("job changed before deadline transition")
                failed = await self._fetch(db, job_id)
                receipt = {
                    "kind": "heartbeat",
                    "status": "failed",
                    "reason": "deadline_expired",
                    "owner": owner,
                    "fencing_token": failed.fencing_token,
                    "revision": _revision(failed),
                    "operator_visible": True,
                }
                db.expunge(failed)
                return _serialize(failed, receipt=receipt)
            expires = (
                now + timedelta(seconds=int(lease_seconds))
                if lease_seconds is not None
                else persisted_expiry
            )
            try:
                persisted_deadline = _as_utc(run.deadline_at)
            except ValueError as exc:
                raise DurableJobLeaseError("job deadline metadata is malformed") from exc
            if persisted_deadline is not None and expires > persisted_deadline:
                expires = persisted_deadline
            if expires <= now:
                raise DurableJobLeaseError("job deadline has expired")
            heartbeat_conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == expected_state,
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.lease_owner) == owner,
                col(WorkflowRunState.fencing_token) == expected_fence,
                col(WorkflowRunState.lease_expires_at) > now,
            ]
            await _verify_native_child_sql_scope(db, run)
            _append_parent_fence_condition(heartbeat_conditions, run, now=now)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*heartbeat_conditions)
                .values(
                    lease_expires_at=expires,
                    heartbeat_at=now,
                    updated_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("job changed or lease fencing token is stale")
            refreshed = await self._fetch(db, job_id)
            receipt = {
                "kind": "heartbeat",
                "status": "recorded",
                "owner": owner,
                "fencing_token": refreshed.fencing_token,
                "revision": _revision(refreshed),
                "lease_expires_at": refreshed.lease_expires_at.isoformat()
                if refreshed.lease_expires_at
                else None,
                "operator_visible": True,
            }
            db.expunge(refreshed)
            return _serialize(refreshed, receipt=receipt)

    # Keep the shorter name available to scheduler/workflow adapters.
    heartbeat = heartbeat_job

    async def renew_fenced_lease(
        self,
        job_id: str,
        *,
        owner: str,
        fencing_token: int,
        lease_seconds: int,
    ) -> dict[str, Any]:
        """Renew (or re-take, if it expired) a ``FENCED_LEASE_JOB_KINDS`` lease (#1309).

        Valid only while the job is ``running`` with this exact lease owner and
        fencing token; an expired ``lease_expires_at`` alone never refuses. A
        takeover (another claim, or ``recover_stale_jobs`` at boot) bumps the
        fence and moves the job out of this owner's hands, so the renewal is
        refused. The lease stays the job runtime's crash detection: a crashed
        owner never renews, and boot recovery settles its job as before.
        """
        owner = _text(owner)
        if not owner or type(fencing_token) is not int:
            raise DurableJobLeaseError("owner and fencing token are required for a fenced lease renewal")
        if int(lease_seconds) <= 0:
            raise ValueError("lease_seconds must be positive")
        now = _utc_now()
        async with self._session() as db:
            if db.get_bind().dialect.name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, job_id)
            if run.job_kind not in FENCED_LEASE_JOB_KINDS:
                raise DurableJobLeaseError("fenced lease renewal is not available for this job kind")
            if run.status != "running" or run.lease_owner != owner or run.fencing_token != fencing_token:
                raise DurableJobLeaseError("job changed or lease fencing token is stale")
            if _deadline_expired(run, now=now):
                raise DurableJobLeaseError("job deadline has expired")
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.job_kind).in_(sorted(FENCED_LEASE_JOB_KINDS)),
                    col(WorkflowRunState.status) == "running",
                    col(WorkflowRunState.lease_owner) == owner,
                    col(WorkflowRunState.fencing_token) == fencing_token,
                )
                .values(
                    lease_expires_at=now + timedelta(seconds=int(lease_seconds)),
                    heartbeat_at=now,
                    updated_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("job changed or lease fencing token is stale")
            refreshed = await self._fetch(db, job_id)
            db.expunge(refreshed)
            return _serialize(refreshed, receipt={"kind": "fenced_lease_renewal", "status": "recorded",
                                                  "owner": owner, "fencing_token": refreshed.fencing_token,
                                                  "revision": _revision(refreshed), "operator_visible": False})

    async def transfer_lease(
        self,
        job_id: str,
        *,
        owner: str | None = None,
        to_owner: str | None = None,
        from_owner: str | None = None,
        expected_owner: str | None = None,
        fencing_token: int | None = None,
        expected_fencing_token: int | None = None,
        expected_revision: int | None = None,
        lease_seconds: int = 300,
        expected_state: str = "running",
    ) -> dict[str, Any]:
        """Transfer an expired lease under an explicit recovery fence."""
        new_owner = _text(to_owner or owner)
        old_owner = _text(from_owner or expected_owner)
        if not new_owner or not old_owner or new_owner == old_owner:
            raise DurableJobLeaseError("lease transfer requires distinct source and destination owners")
        if int(lease_seconds) <= 0:
            raise ValueError("lease_seconds must be positive")
        now = _utc_now()
        async with self._session() as db:
            run = await self._fetch(db, job_id)
            current_revision = _revision(run)
            if run.status != expected_state:
                raise DurableJobTransitionError(
                    f"lease transfer requires {expected_state} state (current={run.status})"
                )
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            current_fence = int(run.fencing_token or 0)
            expected_fence = (
                int(expected_fencing_token)
                if expected_fencing_token is not None
                else (int(fencing_token) if fencing_token is not None else current_fence)
            )
            if current_fence != expected_fence:
                raise DurableJobLeaseError("durable job fencing token is stale")
            try:
                expiry = _as_utc(run.lease_expires_at)
            except ValueError as exc:
                raise DurableJobLeaseError("job lease metadata is malformed") from exc
            try:
                persisted_deadline = _as_utc(run.deadline_at)
            except ValueError as exc:
                raise DurableJobLeaseError("job deadline metadata is malformed") from exc
            if persisted_deadline is not None and persisted_deadline <= now:
                raise DurableJobTransitionError("job deadline has expired")
            if run.lease_owner != old_owner:
                raise DurableJobLeaseError("lease source owner does not match")
            if expiry is not None and expiry > now:
                raise DurableJobLeaseError("active lease cannot be transferred before expiry")
            transferred_expiry = now + timedelta(seconds=int(lease_seconds))
            if persisted_deadline is not None and transferred_expiry > persisted_deadline:
                transferred_expiry = persisted_deadline
            if transferred_expiry <= now:
                raise DurableJobTransitionError("job deadline has expired")
            transfer_conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == expected_state,
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.lease_owner) == old_owner,
                col(WorkflowRunState.fencing_token) == expected_fence,
                or_(col(WorkflowRunState.lease_expires_at).is_(None), col(WorkflowRunState.lease_expires_at) <= now),
            ]
            await _verify_native_child_sql_scope(db, run)
            _append_parent_fence_condition(transfer_conditions, run, now=now)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*transfer_conditions)
                .values(
                    lease_owner=new_owner,
                    lease_expires_at=transferred_expiry,
                    fencing_token=WorkflowRunState.fencing_token + 1,
                    revision=WorkflowRunState.revision + 1,
                    heartbeat_at=now,
                    updated_at=now,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("job changed before lease transfer")
            transferred = await self._fetch(db, job_id)
            receipt = {
                "kind": "lease_transfer",
                "status": "recorded",
                "previous_owner": old_owner,
                "owner": new_owner,
                "fencing_token": transferred.fencing_token,
                "revision": _revision(transferred),
                "lease_expires_at": transferred.lease_expires_at.isoformat()
                if transferred.lease_expires_at
                else None,
                "operator_visible": True,
            }
            db.expunge(transferred)
            return _serialize(transferred, receipt=receipt)

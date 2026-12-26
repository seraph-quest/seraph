"""Checkpoints, repo-repair reservations, node cleanup, child adoption, artifacts, and GitHub closure.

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


class _DurableJobExecutionMixin(_DurableJobHost):
    async def record_checkpoint(
        self,
        job_id: str,
        *,
        checkpoint_id: str,
        state: Any,
        checkpoint_payload: Any | None = None,
        owner: str,
        fencing_token: int,
        safe: bool = True,
        expected_revision: int | None = None,
        opportunity_preference_witness=None,
        native_physical_reservation=None,
        _repository_completion_witness=None,
    ) -> dict[str, Any]:
        if isinstance(checkpoint_id, str) and checkpoint_id.startswith("repository:"):
            raise DurableJobTransitionError("repository source checkpoints require their fixed capability writer")
        if checkpoint_id == "general-task:current-manifest:v1":
            raise DurableJobTransitionError("general task manifest requires its fixed native writer")
        if isinstance(checkpoint_id, str) and checkpoint_id.startswith("general:delegation:"):
            raise DurableJobTransitionError("specialist delegation requires its fixed reservation writer")
        if isinstance(checkpoint_id, str) and checkpoint_id.startswith(("general:approval:", "general:cleanup:", "general:cancel:")):
            raise DurableJobTransitionError("native transition and callback closure require their fixed writer")
        if checkpoint_id == "native-physical-resource-cleanup":
            raise DurableJobTransitionError("native cleanup requires its fixed resource owner")
        if checkpoint_id in {"document-capacity", "document-child", "document-reaped"}:
            raise DurableJobTransitionError("document process reservation/reap requires its fixed native owner")
        if not _text(checkpoint_id):
            raise ValueError("checkpoint_id is required")
        if _repository_completion_witness is not None:
            from src.workflows.repo_repair_source import (
                verify_recovered_repository_final_writer, capture_recovered_repository_final_writer)
        async with self._session() as db:
            from src.memory.evidence_dependencies import stage_run_dependencies, recheck_run_dependencies
            preflight_run = await self._fetch(db, job_id)
            staged_dependencies = await stage_run_dependencies(db, preflight_run)
            from src.workflows.general_task_guard import stage_native_journal
            await stage_native_journal(db, preflight_run)
            await db.rollback()
            # SQLite WAL readers cannot reliably upgrade a snapshot to a
            # writer while another dispatcher is committing.  Acquire the
            # same immediate writer boundary used by durable admission and
            # repair-capacity reservation before reading the row, preserving
            # the existing fenced CAS below without masking a real conflict.
            bind = db.get_bind()
            if getattr(getattr(bind, "dialect", None), "name", "") == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, job_id)
            if _repository_completion_witness is not None:
                await verify_recovered_repository_final_writer(self, db, run,
                    completion_witness=_repository_completion_witness, kind="checkpoint",
                    descriptor={"checkpoint_id": checkpoint_id, "state": state, "safe": safe,
                        "checkpoint_payload": checkpoint_payload})
            if run.job_kind == "memory.opportunity-preference.v1" and checkpoint_id == "opportunity-preference-source-use":
                from src.work_board.opportunity_preference_native import recheck_native
                await recheck_native(db,run,witness=opportunity_preference_witness)
            from src.workflows.general_task_guard import requires_native_writer, verify_native_writer
            if requires_native_writer(run):
                await verify_native_writer(self, db, run,
                    _repository_completion_witness=_repository_completion_witness)
                from src.work_board.contracts import GENERAL_TASK_NATIVE_CHILD_KIND
                if run.job_kind == GENERAL_TASK_NATIVE_CHILD_KIND:
                    from src.workflows.general_task_guard import assert_general_task_child_current
                    await assert_general_task_child_current(db, run,
                        _repository_completion_witness=_repository_completion_witness)
                if checkpoint_id.startswith(('general:artifact:', 'general:verified:')):
                    from src.workflows.general_task_guard import check_native_writer_source
                    await check_native_writer_source(db, run)
            await recheck_run_dependencies(db, run, staged_dependencies)
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(run, "goal_id", None),
                goal_revision=getattr(run, "goal_revision", None),
                owner_kind=_text(getattr(run, "owner_kind", None)),
                owner_principal_id=getattr(run, "owner_principal_id", None),
                session_id=getattr(run, "session_id", None),
                authority=getattr(run, "declared_authority_json", None),
            )
            if _deadline_expired(run):
                raise DurableJobTransitionError("job deadline has expired")
            if owner is None or fencing_token is None:
                raise DurableJobLeaseError("owner and fencing token are required for checkpoint writes")
            self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            if run.status not in {"running", "paused", "awaiting_approval"}:
                raise DurableJobTransitionError(f"checkpoint not allowed from {run.status}")
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            state_digest = _digest(state)
            receipt = {
                "checkpoint_id": checkpoint_id,
                "state_digest": state_digest,
                "state_keys": sorted(str(key) for key in state.keys()) if isinstance(state, dict) else [],
                "safe": bool(safe),
                "recorded_at": _utc_now().isoformat(),
                "fencing_token": fencing_token,
            }
            if safe and checkpoint_payload is not None:
                # A caller that has already passed its capability-specific
                # checkpoint policy may retain a bounded, JSON-safe payload
                # for recovery.  The legacy/default path remains digest-only.
                if checkpoint_id == "native-physical-resource-reservation":
                    from src.db.models import OperatorSession
                    if (not isinstance(native_physical_reservation, tuple) or len(native_physical_reservation) != 3):
                        raise DurableJobTransitionError("native typed physical reservation is required")
                    binding, authenticated_owner, token_hash = native_physical_reservation
                    if type(binding) is not NativePhysicalCleanupBinding:
                        raise DurableJobTransitionError("native typed physical binding is required")
                    claims = _json_load(run.resource_claims_json, [])
                    if (run.job_kind not in {"connection_source_sync", "browser_interact_v2", "forgejo_form_transaction_v1"}
                        or run.capability_version != {"connection_source_sync":"connection-sync-v1", "browser_interact_v2":"2", "forgejo_form_transaction_v1":"1"}[run.job_kind]
                        or run.owner_kind != "user" or run.status != "running"
                        or run.operator_session_id != run.session_id or len(claims) != 1
                        or run.owner_principal_id != authenticated_owner.principal_id
                        or run.operator_session_id != authenticated_owner.session_id):
                        raise DurableJobTransitionError("native original physical execution changed")
                    root = await db.get(OperatorSession, authenticated_owner.session_id)
                    now = _utc_now()
                    if (root is None or root.principal_id != authenticated_owner.principal_id
                        or not token_hash or root.token_hash != token_hash or root.revoked_at is not None
                        or root.replaced_by_id is not None or root.is_bearer_tombstone
                        or (root_idle := _as_utc(root.idle_expires_at)) is None or root_idle <= now
                        or (root_abs := _as_utc(root.absolute_expires_at)) is None or root_abs <= now):
                        raise DurableJobTransitionError("native original physical Root is inactive")
                    witness = checkpoint_payload.get("witness") if isinstance(checkpoint_payload, dict) else None
                    if (run.owner_principal_id is None or run.operator_session_id is None
                        or run.session_id is None or run.input_digest is None
                        or run.authority_digest is None or run.run_fingerprint is None
                        or run.lease_owner is None):
                        raise DurableJobTransitionError("native original physical execution changed")
                    actual = NativePhysicalCleanupBinding(run.run_identity, _revision(run), run.owner_principal_id,
                        run.operator_session_id, run.session_id, run.input_digest, run.authority_digest,
                        run.run_fingerprint, run.attempt_count, run.lease_owner, run.fencing_token,
                        claims[0], _digest(witness))
                    if (binding != actual or checkpoint_payload != {"binding": native_physical_cleanup_binding_payload(binding), "witness": witness}
                        or state != checkpoint_payload
                        or any(item.get("checkpoint_id") == checkpoint_id for item in _json_load(run.checkpoint_receipts_json, []))):
                        raise DurableJobTransitionError("native original physical reservation cannot be replaced")
                    _native_physical_witness(run.job_kind, witness, binding)
                    receipt["payload"] = checkpoint_payload
                elif run.job_kind == "goal_public_discovery_v1" and checkpoint_id == "discovery:outcome":
                    from src.guardian.research_plan_contracts import DiscoveryOutcomeCheckpoint
                    typed = DiscoveryOutcomeCheckpoint.model_validate(checkpoint_payload)
                    from src.workflows.research_guard import current_discovery_witness
                    witness = current_discovery_witness()
                    artifact = witness.artifacts.get(typed.artifact_ref.artifact_id)
                    if (artifact is None or artifact["kind"] != "brief" or artifact["reference"] != typed.artifact_ref
                            or artifact["parsed"]["coverage"]["outcome_state"] != typed.state
                            or artifact["parsed"]["coverage"]["status"] != typed.coverage
                            or artifact["parsed"]["coverage"]["sources"] != checkpoint_payload["sources"]):
                        raise DurableJobTransitionError("programme final checkpoint differs from original physical brief")
                    receipt["payload"] = typed.model_dump(mode="json")
                else:
                    receipt["payload"] = _safe_structure(checkpoint_payload)
            elif checkpoint_id == "native-physical-resource-reservation":
                raise DurableJobTransitionError("native physical reservation must be safe and typed")
            # Repair reservation history is part of the physical execution
            # fence.  Do not let the generic checkpoint writer treat malformed
            # JSON as an empty legacy history and evict that fence.
            if self._repo_repair_claimed(run):
                self._repo_repair_reservation_state(run)
            existing = _json_load(run.checkpoint_receipts_json, [])
            existing = [item for item in existing if isinstance(item, dict) and item.get("checkpoint_id") != checkpoint_id]
            existing.append(receipt)
            now = _utc_now()
            checkpoint_conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == run.status,
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.fencing_token) == fencing_token,
                col(WorkflowRunState.lease_owner) == owner,
                col(WorkflowRunState.lease_expires_at) > now,
            ]
            await _verify_native_child_sql_scope(db, run,
                _repository_completion_witness=_repository_completion_witness)
            _append_parent_fence_condition(checkpoint_conditions, run, now=now,
                _repository_completion_witness=_repository_completion_witness)
            result_update = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*checkpoint_conditions)
                .values(
                    checkpoint_receipts_json=_canonical(_github_recovery_history(run, existing, kind="checkpoint")),
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(result_update):
                raise DurableJobLeaseError("stale job fencing token")
            refreshed = await self._fetch(db, job_id)
            if _repository_completion_witness is not None:
                await capture_recovered_repository_final_writer(self, db, refreshed,
                    completion_witness=_repository_completion_witness, kind="checkpoint")
            db.expunge(refreshed)
            return _serialize(refreshed, receipt={"kind": "checkpoint", "status": "recorded", **receipt})

    @staticmethod
    def _repo_repair_reservation_state(run: WorkflowRunState) -> dict[str, Any] | None:
        """Read the latest exact repair reservation marker from checkpoints."""

        raw = getattr(run, "checkpoint_receipts_json", None)
        if raw is None or not str(raw).strip():
            checkpoints = []
        else:
            try:
                checkpoints = json.loads(raw)
            except (TypeError, json.JSONDecodeError) as exc:
                raise DurableJobTransitionError(
                    "repository repair reservation history is malformed"
                ) from exc
        if not isinstance(checkpoints, list):
            raise DurableJobTransitionError("repository repair reservation history is malformed")
        for item in reversed(checkpoints):
            if not isinstance(item, Mapping):
                continue
            checkpoint_id = _text(item.get("checkpoint_id"))
            if checkpoint_id not in {
                "repo-repair-execution-reservation",
                "repo-repair-execution-release",
            }:
                continue
            payload = item.get("payload")
            if not isinstance(payload, Mapping) or _text(payload.get("kind")) != "repo_repair_execution_reservation":
                raise DurableJobTransitionError("repository repair reservation marker is malformed")
            status = _text(payload.get("status"))
            if status not in {"held", "released"}:
                raise DurableJobTransitionError("repository repair reservation status is malformed")
            try:
                raw_fence = payload.get("fence")
                if raw_fence is None:
                    raise TypeError("missing fence")
                fence = int(raw_fence)
            except (TypeError, ValueError, OverflowError) as exc:
                raise DurableJobTransitionError("repository repair reservation fence is malformed") from exc
            if (
                not _text(payload.get("job_id"))
                or not _text(payload.get("attempt_id"))
                or fence <= 0
                or not _text(payload.get("authority_digest"))
            ):
                raise DurableJobTransitionError("repository repair reservation identity is malformed")
            if status == "released" and payload.get("readback_scope") == "process_cleanup_only":
                declared = _json_load(run.declared_authority_json, {})
                if (run.job_kind != "engineering.repo-repair.v1" or declared.get("sandbox_profile") != "repo-node24-npm-v1"
                    or payload.get("cleanup_receipt_verified") is not True or payload.get("cleanup_proven") is not True
                    or _text(payload.get("outcome_status")) != "unknown_external_effect"
                    or re.fullmatch(r"[0-9a-f]{64}", _text(payload.get("process_cleanup_readback_sha256"))) is None):
                    raise DurableJobTransitionError("repository repair process cleanup release proof is malformed")
            elif status == "released" and (
                payload.get("cleanup_proven") is not True
                or payload.get("readback_verified") is not True
                or _text(payload.get("outcome_status")) not in {"succeeded", "degraded", "failed", "cancelled"}
            ):
                raise DurableJobTransitionError("repository repair release proof is malformed")
            return dict(payload)
        return None

    @staticmethod
    def _repo_repair_claimed(run: WorkflowRunState) -> bool:
        raw = getattr(run, "resource_claims_json", None)
        if raw is None or not str(raw).strip():
            return False
        try:
            claims = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise DurableJobTransitionError("repository repair resource claims are malformed") from exc
        if not isinstance(claims, list):
            raise DurableJobTransitionError("repository repair resource claims are malformed")
        return isinstance(claims, list) and "repo-repair-execution" in {
            _text(value) for value in claims
        }

    @staticmethod
    def _repo_repair_reservation_matches(
        payload: Mapping[str, Any] | None,
        *,
        job_id: str,
        attempt_id: str,
        fence: int,
        authority_digest: str,
    ) -> bool:
        if not isinstance(payload, Mapping):
            return False
        try:
            raw_observed_fence = payload.get("fence")
            if raw_observed_fence is None:
                return False
            observed_fence = int(raw_observed_fence)
        except (TypeError, ValueError, OverflowError):
            return False
        return (
            _text(payload.get("job_id")) == job_id
            and _text(payload.get("attempt_id")) == attempt_id
            and observed_fence == fence
            and _text(payload.get("authority_digest")) == authority_digest
        )

    async def reserve_repo_repair_execution(
        self,
        job_id: str,
        *,
        owner: str,
        fencing_token: int,
        attempt_id: str,
        authority_digest: str,
        execution_deadline_at: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Atomically reserve the one physical repair execution slot.

        The flock is acquired by the dispatcher before this method.  SQLite's
        immediate transaction makes the durable reservation the final race
        authority across dispatcher processes and preserves it after process
        death.  A reservation is idempotent only for the exact same job,
        attempt, fence, and authority digest.
        """

        job_id = _text(job_id)
        owner = _text(owner)
        attempt_id = _text(attempt_id)
        authority_digest = _text(authority_digest)
        try:
            fencing_token = int(fencing_token)
        except (TypeError, ValueError, OverflowError) as exc:
            raise DurableJobLeaseError("repository repair reservation fence is malformed") from exc
        if not job_id or not owner or not attempt_id or not authority_digest or fencing_token <= 0:
            raise DurableJobLeaseError("repository repair reservation identity is incomplete")
        async with self._session() as db:
            bind = db.get_bind()
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
            if dialect_name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, job_id)
            if run.status != "running":
                raise DurableJobAdmissionDenied(
                    "repo_repair_execution_job_not_running",
                    goal_id=_text(getattr(run, "goal_id", None)) or None,
                )
            if not self._repo_repair_claimed(run):
                raise DurableJobTransitionError("repository repair execution claim is missing")
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(run, "goal_id", None),
                goal_revision=getattr(run, "goal_revision", None),
                owner_kind=_text(getattr(run, "owner_kind", None)),
                owner_principal_id=getattr(run, "owner_principal_id", None),
                session_id=getattr(run, "session_id", None),
                authority=getattr(run, "declared_authority_json", None),
            )
            self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            current = self._repo_repair_reservation_state(run)
            if current is not None and _text(current.get("status")) == "held":
                if self._repo_repair_reservation_matches(
                    current,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    fence=fencing_token,
                    authority_digest=authority_digest,
                ):
                    db.expunge(run)
                    return _serialize(
                        run,
                        receipt={
                            "kind": "repo_repair_execution_reservation",
                            "status": "deduped",
                            "job_id": job_id,
                            "attempt_id": attempt_id,
                            "fence": fencing_token,
                            "authority_digest": authority_digest,
                            "execution_deadline_at": current.get("execution_deadline_at"),
                            "operator_visible": True,
                        },
                    )
                raise DurableJobAdmissionDenied(
                    "repo_repair_execution_busy",
                    goal_id=_text(getattr(run, "goal_id", None)) or None,
                )
            if current is not None and _text(current.get("status")) == "released":
                if self._repo_repair_reservation_matches(
                    current,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    fence=fencing_token,
                    authority_digest=authority_digest,
                ):
                    raise DurableJobTransitionError("repository repair execution reservation already settled")
                raise DurableJobAdmissionDenied(
                    "repo_repair_execution_busy",
                    goal_id=_text(getattr(run, "goal_id", None)) or None,
                )

            rows = (
                await db.execute(
                    select(WorkflowRunState).where(
                        col(WorkflowRunState.record_schema_version) >= DURABLE_JOB_RECORD_SCHEMA_VERSION,
                        col(WorkflowRunState.run_identity) != job_id,
                        col(WorkflowRunState.job_kind) == "engineering.repo-repair.v1",
                        # Keep the BEGIN IMMEDIATE section bounded to the
                        # repair resource.  The Python pass below still
                        # validates the canonical JSON claim exactly.
                        col(WorkflowRunState.resource_claims_json).contains("repo-repair-execution"),
                        col(WorkflowRunState.checkpoint_receipts_json).contains(
                            "repo_repair_execution_reservation"
                        ),
                    )
                )
            ).scalars().all()
            for other in rows:
                if not self._repo_repair_claimed(other):
                    continue
                other_reservation = self._repo_repair_reservation_state(other)
                if isinstance(other_reservation, Mapping) and _text(other_reservation.get("status")) == "held":
                    raise DurableJobAdmissionDenied(
                        "repo_repair_execution_busy",
                        goal_id=_text(getattr(run, "goal_id", None)) or None,
                    )

            payload = {
                "kind": "repo_repair_execution_reservation",
                "status": "held",
                "job_id": job_id,
                "attempt_id": attempt_id,
                "fence": fencing_token,
                "authority_digest": authority_digest,
                "execution_deadline_at": execution_deadline_at,
                "operator_visible": True,
                "recorded_at": _utc_now().isoformat(),
            }
            existing = _json_load(run.checkpoint_receipts_json, [])
            existing = [
                item
                for item in existing
                if isinstance(item, Mapping)
                and _text(item.get("checkpoint_id")) != "repo-repair-execution-reservation"
            ]
            receipt = {
                "checkpoint_id": "repo-repair-execution-reservation",
                "state_digest": _digest(payload),
                "state_keys": sorted(payload),
                "safe": True,
                "recorded_at": _utc_now().isoformat(),
                "fence": fencing_token,
                "payload": _safe_structure(payload),
            }
            existing.append(receipt)
            now = _utc_now()
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.status) == "running",
                    col(WorkflowRunState.revision) == current_revision,
                    col(WorkflowRunState.fencing_token) == fencing_token,
                    col(WorkflowRunState.lease_owner) == owner,
                    col(WorkflowRunState.lease_expires_at) > now,
                )
                .values(
                    checkpoint_receipts_json=_canonical(_github_recovery_history(run, existing, kind="checkpoint")),
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("repository repair reservation fence is stale")
            refreshed = await self._fetch(db, job_id)
            db.expunge(refreshed)
            return _serialize(
                refreshed,
                receipt={
                    "kind": "repo_repair_execution_reservation",
                    "status": "held",
                    "job_id": job_id,
                    "attempt_id": attempt_id,
                    "fence": fencing_token,
                    "authority_digest": authority_digest,
                    "execution_deadline_at": execution_deadline_at,
                    "operator_visible": True,
                },
            )

    async def settle_repo_repair_execution(
        self,
        job_id: str,
        *,
        attempt_id: str,
        fencing_token: int,
        authority_digest: str,
        cleanup_proven: bool,
        readback_verified: bool,
        outcome_status: str,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Publish reservation release only after exact cleanup/readback proof."""

        if not cleanup_proven or not readback_verified:
            raise DurableJobTransitionError("repository repair cleanup/readback is not proven")
        if outcome_status not in {"succeeded", "degraded", "failed", "cancelled"}:
            raise DurableJobTransitionError("repository repair outcome is not terminal")
        try:
            fencing_token = int(fencing_token)
        except (TypeError, ValueError, OverflowError) as exc:
            raise DurableJobLeaseError("repository repair release fence is malformed") from exc
        job_id = _text(job_id)
        attempt_id = _text(attempt_id)
        authority_digest = _text(authority_digest)
        async with self._session() as db:
            bind = db.get_bind()
            if getattr(getattr(bind, "dialect", None), "name", "") == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, job_id)
            if run.status not in {"succeeded", "degraded", "failed", "cancelled"}:
                raise DurableJobTransitionError("repository repair job is not terminally published")
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            current = self._repo_repair_reservation_state(run)
            if current is None:
                raise DurableJobTransitionError("repository repair reservation is missing")
            if not self._repo_repair_reservation_matches(
                current,
                job_id=job_id,
                attempt_id=attempt_id,
                fence=fencing_token,
                authority_digest=authority_digest,
            ):
                raise DurableJobLeaseError("repository repair reservation identity changed")
            if _text(current.get("status")) == "released":
                db.expunge(run)
                return _serialize(
                    run,
                    receipt={
                        "kind": "repo_repair_execution_release",
                        "status": "deduped",
                        "job_id": job_id,
                        "attempt_id": attempt_id,
                        "fence": fencing_token,
                        "operator_visible": True,
                    },
                )
            payload = {
                "kind": "repo_repair_execution_reservation",
                "status": "released",
                "job_id": job_id,
                "attempt_id": attempt_id,
                "fence": fencing_token,
                "authority_digest": authority_digest,
                "execution_deadline_at": current.get("execution_deadline_at"),
                "outcome_status": outcome_status,
                "cleanup_proven": True,
                "readback_verified": True,
                "operator_visible": True,
                "recorded_at": _utc_now().isoformat(),
            }
            existing = _json_load(run.checkpoint_receipts_json, [])
            existing = [
                item
                for item in existing
                if isinstance(item, Mapping)
                and _text(item.get("checkpoint_id")) != "repo-repair-execution-release"
            ]
            existing.append(
                {
                    "checkpoint_id": "repo-repair-execution-release",
                    "state_digest": _digest(payload),
                    "state_keys": sorted(payload),
                    "safe": True,
                    "recorded_at": _utc_now().isoformat(),
                    "fence": fencing_token,
                    "payload": _safe_structure(payload),
                }
            )
            now = _utc_now()
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(
                    col(WorkflowRunState.run_identity) == job_id,
                    col(WorkflowRunState.revision) == current_revision,
                    col(WorkflowRunState.fencing_token) == fencing_token,
                    col(WorkflowRunState.status).in_(("succeeded", "degraded", "failed", "cancelled")),
                )
                .values(
                    checkpoint_receipts_json=_canonical(_github_recovery_history(run, existing, kind="checkpoint")),
                    updated_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("repository repair release fence is stale")
            refreshed = await self._fetch(db, job_id)
            db.expunge(refreshed)
            return _serialize(
                refreshed,
                receipt={
                    "kind": "repo_repair_execution_release",
                    "status": "released",
                    "job_id": job_id,
                    "attempt_id": attempt_id,
                    "fence": fencing_token,
                    "operator_visible": True,
                },
            )

    async def node_process_cleanup_projection(
        self, job_id: str, *, expected_revision: int, original_dispatch: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Expose recorded physical settlement, never execution/artifact success.

        This is a read-only historical projection. Live goal/approval expiry is
        deliberately not a reason to erase an already recorded cleanup fact.
        The canonical reservation parser and original dispatch binding remain
        the authority; arbitrary checkpoint flags are not public proof.
        """
        unverified = {"status": "unverified", "physical_capacity_released": False,
                      "cleanup_receipt_verified": False, "readback_scope": None}
        async with self._session() as db:
            run = await self._fetch(db, job_id)
            declared = _json_load(run.declared_authority_json, {})
            if (run.job_kind != "engineering.repo-repair.v1" or run.status != "unknown_external_effect"
                or declared.get("sandbox_profile") != "repo-node24-npm-v1" or declared.get("executor_kind") != "local"
                or _revision(run) != expected_revision):
                return unverified
            try:
                reservation = self._repo_repair_reservation_state(run)
            except DurableJobTransitionError:
                return unverified
            dispatches = [item for item in _json_load(run.checkpoint_receipts_json, [])
                          if isinstance(item, dict) and isinstance(item.get("payload"), dict)
                          and item["payload"].get("phase") == "executor_dispatch_reserved"]
            if not dispatches:
                return unverified
            envelope = dispatches[-1]
            dispatch = {**envelope["payload"], "fencing_token": envelope.get("fencing_token")}
            fence = dispatch.get("fencing_token")
            attempt_id = _text(declared.get("attempt_id"))
            digest = _text(run.authority_digest)
            if (type(fence) is not int or fence <= 0 or fence > 2**53 - 1
                or not attempt_id or len(attempt_id) > 128 or "\x00" in attempt_id
                or len(job_id) > 128 or "\x00" in job_id or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or dispatch != dict(original_dispatch)
                or reservation is None
                or not self._repo_repair_reservation_matches(reservation, job_id=job_id, attempt_id=attempt_id,
                                                           fence=fence, authority_digest=digest)):
                return unverified
            if reservation.get("status") == "held":
                return {**unverified, "status": "held"}
            if reservation.get("readback_scope") != "process_cleanup_only":
                return unverified
            return {"status": "released", "physical_capacity_released": True, "cleanup_receipt_verified": True,
                    "readback_scope": "process_cleanup_only", "job_id": job_id, "attempt_id": attempt_id,
                    "fencing_token": fence, "authority_digest": digest,
                    "process_cleanup_readback_sha256": reservation["process_cleanup_readback_sha256"]}

    async def settle_node_process_cleanup(self, request: NodeProcessCleanupSettlement) -> dict[str, Any]:
        """Release only exact cancelled physical work; retain all task liability."""
        from config.settings import RepoSandboxSettings, settings
        from src.db.models import OperatorSession, RepoRepairProposal as RepoRepairProposalRow, RepoRepairSourcePacket as RepoRepairSourcePacketRow
        from src.execution.repo_node import NodeRepoRepairExecutor, PROFILE
        from src.workflows.repo_repair import _proposal_authority_payload, _authority_digest

        if type(request) is not NodeProcessCleanupSettlement:
            raise DurableJobTransitionError("Node cleanup settlement request is invalid")
        async with self._session() as db:
            if db.get_bind().dialect.name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, request.job_id)
            declared = _json_load(run.declared_authority_json, {})
            if (run.status != "unknown_external_effect" or run.job_kind != "engineering.repo-repair.v1"
                or declared.get("sandbox_profile") != PROFILE or declared.get("executor_kind") != "local"
                or _revision(run) != request.expected_revision
                or run.owner_principal_id != request.owner_principal_id
                or (run.operator_session_id or run.session_id) != request.owner_session_id):
                raise DurableJobLeaseError("Node original cleanup row or revision changed")
            session = await db.get(OperatorSession, request.owner_session_id)
            now = _utc_now()
            if (session is None or session.principal_id != request.owner_principal_id or session.revoked_at is not None
                or session.replaced_by_id is not None or session.is_bearer_tombstone
                or (session_idle := _as_utc(session.idle_expires_at)) is None or session_idle <= now
                or (session_abs := _as_utc(session.absolute_expires_at)) is None or session_abs <= now):
                raise DurableJobTransitionError("Node original operator root is not live")
            proposals = (await db.execute(select(RepoRepairProposalRow).where(
                RepoRepairProposalRow.workflow_run_id == request.job_id,
                RepoRepairProposalRow.owner_principal_id == request.owner_principal_id,
                RepoRepairProposalRow.owner_session_id == request.owner_session_id,
                RepoRepairProposalRow.work_board_task_id == declared.get("task_id"),
                RepoRepairProposalRow.work_board_attempt_id == declared.get("attempt_id"),
            ))).scalars().all()
            if len(proposals) != 1:
                raise DurableJobTransitionError("Node original immutable proposal is missing")
            proposal = proposals[0]
            canonical = _proposal_authority_payload(proposal)
            if (_authority_digest(canonical) != proposal.authority_digest
                or any(request.authority.get(key) != value for key,value in canonical.items() if value not in (None,"",[],{}))
                or proposal.status not in {"approved","consumed","execution_failed","blocked"}
                or str(proposal.goal_id or "") != str(run.goal_id or "")
                or int(proposal.goal_revision) != int(run.goal_revision or 0)):
                raise DurableJobTransitionError("Node original immutable proposal authority changed")
            packet = await db.get(RepoRepairSourcePacketRow, proposal.source_packet_id)
            if (packet is None or packet.state != "verified" or packet.workflow_run_id != request.job_id
                or packet.owner_principal_id != request.owner_principal_id or packet.owner_session_id != request.owner_session_id
                or packet.work_board_task_id != proposal.work_board_task_id or packet.work_board_attempt_id != proposal.work_board_attempt_id
                or packet.base_snapshot_digest != proposal.base_snapshot_digest or packet.source_manifest_digest != proposal.source_digest):
                raise DurableJobTransitionError("Node original source binding changed")
            reservation = self._repo_repair_reservation_state(run)
            if reservation is None or reservation.get("status") not in {"held","released"}:
                raise DurableJobTransitionError("Node physical reservation is missing")
            if reservation.get("status") == "released" and reservation.get("readback_scope") != "process_cleanup_only":
                raise DurableJobTransitionError("Node physical reservation has a different settlement")
            dispatches = [item for item in _json_load(run.checkpoint_receipts_json, [])
                          if isinstance(item,dict) and isinstance(item.get("payload"),dict)
                          and item["payload"].get("phase") == "executor_dispatch_reserved"]
            if not dispatches:
                raise DurableJobTransitionError("Node original dispatch is missing")
            envelope = dispatches[-1]
            dispatch = {**envelope["payload"], "fencing_token": envelope.get("fencing_token")}
            if (dispatch != dict(request.dispatch) or type(dispatch.get("fencing_token")) is not int
                or dispatch.get("executor_kind") != "local" or dispatch.get("job_id") != request.job_id
                or dispatch.get("authority_digest") != run.authority_digest
                or dispatch.get("attempt") != run.attempt_count or dispatch.get("attempt_id") != proposal.work_board_attempt_id
                or dispatch.get("base_digest") != proposal.base_snapshot_digest
                or request.authority.get("base_digest") != proposal.base_snapshot_digest
                or request.authority.get("profile") != PROFILE or request.authority.get("executor_kind") != "local"
                or request.authority.get("attempt_id") != proposal.work_board_attempt_id
                or request.authority.get("fencing_token") != dispatch["fencing_token"]
                or run.authority_digest is None
                or not self._repo_repair_reservation_matches(reservation, job_id=request.job_id,
                    attempt_id=proposal.work_board_attempt_id, fence=dispatch["fencing_token"], authority_digest=run.authority_digest)):
                raise DurableJobLeaseError("Node original dispatch/reservation changed")
            executor = NodeRepoRepairExecutor(RepoSandboxSettings(profile="repo-node24-npm-v1"), workspace_dir=settings.workspace_dir)
            with executor._job_marker_lock(request.job_id):
                digest = executor._process_cleanup_readback_locked(job_id=request.job_id, attempt_id=proposal.work_board_attempt_id,
                    authority_digest=run.authority_digest, fencing_token=dispatch["fencing_token"], authority=request.authority)
                if reservation.get("status") == "released":
                    if reservation.get("process_cleanup_readback_sha256") != digest:
                        raise DurableJobTransitionError("Node settled cleanup readback changed")
                    db.expunge(run)
                    return _serialize(run, receipt={"kind":"repo_repair_process_cleanup_release","status":"deduped",
                                                   "readback_scope":"process_cleanup_only"})
                payload = {**reservation, "status":"released", "outcome_status":"unknown_external_effect",
                           "cleanup_proven":True, "cleanup_receipt_verified":True, "process_cleanup_readback_sha256":digest,
                           "readback_scope":"process_cleanup_only", "recorded_at":now.isoformat()}
                history = _json_load(run.checkpoint_receipts_json, [])
                history.append({"checkpoint_id":"repo-repair-execution-release", "state_digest":_digest(payload),
                                "state_keys":sorted(payload), "safe":True, "recorded_at":now.isoformat(),
                                "fence":dispatch["fencing_token"], "payload":payload})
                updated = await db.execute(update(WorkflowRunState).execution_options(synchronize_session=False).where(
                    col(WorkflowRunState.run_identity) == request.job_id, col(WorkflowRunState.revision) == request.expected_revision,
                    col(WorkflowRunState.fencing_token) == run.fencing_token, col(WorkflowRunState.status) == "unknown_external_effect",
                ).values(checkpoint_receipts_json=_canonical(_github_recovery_history(run, history, kind="checkpoint")),
                         updated_at=now, revision=WorkflowRunState.revision + 1))
                if not _rowcount_is_one(updated):
                    raise DurableJobLeaseError("Node physical cleanup CAS is stale")
            refreshed = await self._fetch(db, request.job_id)
            db.expunge(refreshed)
            return _serialize(refreshed, receipt={"kind":"repo_repair_process_cleanup_release", **payload})

    async def adopt_routine_publication_child(
        self,
        parent_job_id: str,
        child_job_id: str,
        *,
        parent_owner: str,
        parent_fencing_token: int,
        expected_parent_revision: int,
        expected_child_parent_fencing_token: int,
        expected_child_revision: int,
        m3_job_id: str,
        approval_id: str,
        expected_m3_binding: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Rebind one approval-held routine publication child after recovery.

        This is deliberately narrower than a generic child reparent operation:
        the deterministic routine child and its exact M3 job must still be in
        the no-dispatch approval phase. The child relation and both matching
        checkpoints are updated with CAS while the recovered parent lease is
        current. A crashed caller can safely repeat the operation because the
        newly written ``prepared`` checkpoint carries the same M3 identity.
        """

        parent_job_id = _text(parent_job_id)
        child_job_id = _text(child_job_id)
        m3_job_id = _text(m3_job_id)
        approval_id = _text(approval_id)
        parent_owner = _text(parent_owner)
        try:
            parent_fencing_token = int(parent_fencing_token)
            expected_child_parent_fencing_token = int(expected_child_parent_fencing_token)
            expected_parent_revision = int(expected_parent_revision)
            expected_child_revision = int(expected_child_revision)
        except (TypeError, ValueError, OverflowError) as exc:
            raise DurableJobLeaseError("routine publication adoption binding is malformed") from exc
        if (
            not parent_job_id
            or not child_job_id
            or not m3_job_id
            or not approval_id
            or not parent_owner
            or parent_fencing_token <= 0
            or expected_child_parent_fencing_token <= 0
            or not isinstance(expected_m3_binding, Mapping)
        ):
            raise DurableJobLeaseError("routine publication adoption binding is incomplete")

        expected_binding = dict(expected_m3_binding)
        required_binding_fields = {
            "routine_id",
            "routine_revision",
            "routine_version",
            "package_digest",
            "parent_invocation_job_id",
            "publication_child_job_id",
            "invocation_uuid",
            "owner_principal_id",
            "owner_session_id",
            "goal_id",
            "goal_revision",
            "source_watch_id",
            "connection_id",
            "connection_revision",
            "repository",
            "action",
            "operation_uuid",
        }
        if set(expected_binding) != required_binding_fields:
            raise DurableJobLeaseError("routine publication adoption binding fields are invalid")
        if (
            expected_binding.get("parent_invocation_job_id") != parent_job_id
            or expected_binding.get("publication_child_job_id") != child_job_id
        ):
            raise DurableJobLeaseError("routine publication adoption identity is stale")

        async with self._session() as db:
            bind = db.get_bind()
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
            if dialect_name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            now = _utc_now()
            parent = await self._fetch(db, parent_job_id)
            child = await self._fetch(db, child_job_id)
            m3 = await self._fetch(db, m3_job_id)
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(parent, "goal_id", None),
                goal_revision=getattr(parent, "goal_revision", None),
                owner_kind=_text(getattr(parent, "owner_kind", None)),
                owner_principal_id=getattr(parent, "owner_principal_id", None),
                session_id=getattr(parent, "session_id", None),
                authority=getattr(parent, "declared_authority_json", None),
            )
            if (
                parent.status != "running"
                or _revision(parent) != expected_parent_revision
                or int(parent.fencing_token or 0) != parent_fencing_token
                or _text(parent.lease_owner) != parent_owner
                or (parent_expires := _as_utc(parent.lease_expires_at)) is None
                or parent_expires <= now
                or _deadline_expired(parent, now=now)
            ):
                raise DurableJobLeaseError("recovered routine parent lease changed")
            self._assert_lease(parent, owner=parent_owner, fencing_token=parent_fencing_token)

            parent_authority = _json_load(parent.declared_authority_json, {})
            child_authority = _json_load(child.declared_authority_json, {})
            m3_authority = _json_load(m3.declared_authority_json, {})
            m3_inputs = _json_load(m3.arguments_json, {})
            if not all(
                isinstance(value, Mapping)
                for value in (parent_authority, child_authority, m3_authority, m3_inputs)
            ):
                raise DurableJobTransitionError("routine publication authority is malformed")
            if (
                parent.job_kind != "routine_invocation"
                or parent.owner_kind != "user"
                or child.job_kind != "routine_github_followthrough_child"
                or child.owner_kind != "user"
                or child.run_identity != child_job_id
                or child.parent_job_id != parent_job_id
                or int(child.parent_fencing_token or 0)
                != expected_child_parent_fencing_token
                or _revision(child) != expected_child_revision
                or child.owner_principal_id != parent.owner_principal_id
                or child.session_id != parent.session_id
                or child.goal_id != parent.goal_id
                or child.goal_revision != parent.goal_revision
                or child_authority.get("parent_job_id") != parent_job_id
                or int(child_authority.get("parent_fencing_token") or 0)
                != expected_child_parent_fencing_token
                or child_authority.get("routine_invocation_job_id") != parent_job_id
                or child_authority.get("step_id") != "github_followthrough"
                or child_authority.get("m3_job_id") != m3_job_id
                or child_authority.get("publication_operation_uuid")
                != expected_binding.get("operation_uuid")
            ):
                raise DurableJobLeaseError("routine publication child binding changed")

            if child.status == "blocked":
                if child.lease_owner is not None or child.lease_expires_at is not None:
                    raise DurableJobLeaseError("blocked publication child still has a lease")
            elif child.status == "running":
                child_expiry = _as_utc(child.lease_expires_at)
                if (
                    not child.lease_owner
                    or child_expiry is None
                    or child_expiry > now
                ):
                    raise DurableJobLeaseError("publication child still has a live lease")
            else:
                raise DurableJobTransitionError("publication child is not recoverably approval-held")

            child_effects = _effect_ledger_or_raise(child.effect_receipts_json)
            safe_approval_hold = False
            if len(child_effects) == 1:
                child_effect = child_effects[0]
                effect_details = (
                    child_effect.get("details")
                    if isinstance(child_effect, Mapping)
                    else None
                )
                safe_approval_hold = (
                    child_effect.get("effect_type") == "guardian_routine_child"
                    and child_effect.get("status") == "blocked"
                    and child_effect.get("target_path") == f"routine-child:{child_job_id}"
                    and isinstance(effect_details, Mapping)
                    and dict(effect_details)
                    == {
                        "step_id": "github_followthrough",
                        "reason": "awaiting_publication_approval",
                        "status": "awaiting_approval",
                        "approval_id": approval_id,
                    }
                )
            if _job_has_unsafe_effects(child_effects) or (child_effects and not safe_approval_hold):
                raise DurableJobTransitionError(
                    "publication child has effect history requiring reconciliation"
                )

            checkpoints = _json_load(child.checkpoint_receipts_json, [])
            if not isinstance(checkpoints, list):
                raise DurableJobTransitionError("publication child checkpoint history is malformed")
            adoption = next(
                (
                    item
                    for item in reversed(checkpoints)
                    if isinstance(item, Mapping)
                    and item.get("checkpoint_id")
                    in {"routine-child:adoption_pending", "routine-child:prepared"}
                ),
                None,
            )
            adoption_payload = adoption.get("payload") if isinstance(adoption, Mapping) else None
            if (
                not isinstance(adoption, Mapping)
                or not isinstance(adoption_payload, Mapping)
                or adoption_payload.get("m3_job_id") != m3_job_id
                or adoption_payload.get("publication_operation_uuid")
                != expected_binding.get("operation_uuid")
            ):
                raise DurableJobTransitionError("routine publication adoption checkpoint is missing")
            if adoption.get("checkpoint_id") == "routine-child:adoption_pending" and (
                adoption_payload.get("status") != "prepare_pending"
            ):
                raise DurableJobTransitionError("routine publication adoption checkpoint is invalid")

            parent_owner_id = _text(parent.owner_principal_id)
            owner_session_id = _text(parent.session_id)
            if (
                parent_authority.get("routine_id") != expected_binding.get("routine_id")
                or int(parent_authority.get("routine_revision") or 0)
                != expected_binding.get("routine_revision")
                or int(parent_authority.get("routine_version") or 0)
                != expected_binding.get("routine_version")
                or parent_authority.get("package_digest") != expected_binding.get("package_digest")
                or parent_authority.get("invocation_uuid") != expected_binding.get("invocation_uuid")
                or parent_authority.get("source_watch_id") != expected_binding.get("source_watch_id")
                or parent_authority.get("github_connection_id") != expected_binding.get("connection_id")
                or int(parent_authority.get("github_connection_revision") or 0)
                != expected_binding.get("connection_revision")
                or parent_authority.get("github_repository") != expected_binding.get("repository")
                or parent_authority.get("github_action") != expected_binding.get("action")
                or expected_binding.get("owner_principal_id") != parent_owner_id
                or expected_binding.get("owner_session_id") != owner_session_id
                or expected_binding.get("goal_id") != parent.goal_id
                or expected_binding.get("goal_revision") != parent.goal_revision
            ):
                raise DurableJobLeaseError("routine publication parent binding changed")
            if (
                child_authority.get("routine_id") != expected_binding.get("routine_id")
                or int(child_authority.get("routine_revision") or 0)
                != expected_binding.get("routine_revision")
                or int(child_authority.get("routine_version") or 0)
                != expected_binding.get("routine_version")
                or child_authority.get("package_digest") != expected_binding.get("package_digest")
                or child_authority.get("invocation_uuid") != expected_binding.get("invocation_uuid")
            ):
                raise DurableJobLeaseError("routine publication child authority changed")

            m3_effects = _effect_ledger_or_raise(m3.effect_receipts_json)
            m3_checkpoints = _json_load(m3.checkpoint_receipts_json, [])
            m3_binding = m3_authority.get("routine_binding")
            if (
                m3.job_kind != "github_followthrough_v1"
                or m3.owner_kind != "user"
                or m3.owner_principal_id != parent_owner_id
                or m3.session_id != owner_session_id
                or m3.goal_id != parent.goal_id
                or m3.goal_revision != parent.goal_revision
                or m3.status not in {"awaiting_approval", "queued"}
                or not isinstance(m3_binding, Mapping)
                or dict(m3_binding) != expected_binding
                or m3_inputs.get("routine_binding") != expected_binding
                or m3_authority.get("approval_id") != approval_id
                or not m3.input_digest
                or _digest(m3_authority) != m3.authority_digest
                or _job_has_unsafe_effects(m3_effects)
                or any(item.get("effect_type") == "github_publication" for item in m3_effects)
                or not isinstance(m3_checkpoints, list)
                or any(
                    isinstance(item, Mapping)
                    and item.get("checkpoint_id") == "github-followthrough:dispatch_guard"
                    for item in m3_checkpoints
                )
            ):
                raise DurableJobTransitionError("routine publication M3 is not safely approval-held")

            approval = (
                await db.execute(
                    select(ApprovalRequest).where(col(ApprovalRequest.id) == approval_id)
                )
            ).scalars().first()
            allowed_approval_statuses = (
                {"pending", "approved"}
                if m3.status == "awaiting_approval"
                else {"approved", "consumed"}
            )
            approval_expiry = _as_utc(approval.expires_at) if approval is not None else None
            if (
                approval is None
                or approval.status not in allowed_approval_statuses
                or approval.owner_principal_id != parent_owner_id
                or _text(approval.operator_session_id or approval.session_id) != owner_session_id
                or approval_expiry is None
                or approval_expiry <= now
            ):
                raise DurableJobTransitionError("routine publication approval is no longer current")

            current_parent_fence = int(parent.fencing_token or 0)
            original_child_authority = dict(child_authority)
            rebound_child_authority = {
                **original_child_authority,
                "parent_fencing_token": current_parent_fence,
            }
            child_authority_json = _canonical(_safe_structure(rebound_child_authority))
            approval_context_json = child_authority_json
            child_payload = {
                "m3_job_id": m3_job_id,
                "approval_id": approval_id,
                "status": str(m3.status),
                "recovery": "adopted_child_checkpoint",
                "previous_parent_fencing_token": expected_child_parent_fencing_token,
                "parent_fencing_token": current_parent_fence,
            }
            parent_payload = {
                "step_id": "github_followthrough",
                "child_job_id": child_job_id,
                "m3_job_id": m3_job_id,
                "approval_id": approval_id,
                "status": str(m3.status),
                "recovery": "adopted_child_checkpoint",
                "parent_fencing_token": current_parent_fence,
            }

            def append_checkpoint(raw: str | None, checkpoint_id: str, state: Any, payload: Any, fence: int) -> str:
                history = _json_load(raw, [])
                if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
                    raise DurableJobTransitionError("durable checkpoint history is malformed")
                receipt = {
                    "checkpoint_id": checkpoint_id,
                    "state_digest": _digest(state),
                    "state_keys": sorted(str(key) for key in state.keys()) if isinstance(state, Mapping) else [],
                    "safe": True,
                    "recorded_at": now.isoformat(),
                    "fencing_token": fence,
                    "payload": _safe_structure(payload),
                }
                updated = [item for item in history if item.get("checkpoint_id") != checkpoint_id]
                updated.append(receipt)
                return _canonical(_bounded_checkpoint_receipts(updated))

            child_checkpoints_json = append_checkpoint(
                child.checkpoint_receipts_json,
                "routine-child:prepared",
                {"step_id": "github_followthrough", **child_payload},
                child_payload,
                int(child.fencing_token or 0),
            )
            parent_checkpoints_json = append_checkpoint(
                parent.checkpoint_receipts_json,
                "routine:publication_child_recorded",
                {"step_id": "github_followthrough", "child_job_id": child_job_id, "m3_job_id": m3_job_id},
                parent_payload,
                current_parent_fence,
            )

            parent_conditions = [
                col(WorkflowRunState.run_identity) == parent_job_id,
                col(WorkflowRunState.status) == "running",
                col(WorkflowRunState.revision) == expected_parent_revision,
                col(WorkflowRunState.lease_owner) == parent_owner,
                col(WorkflowRunState.lease_expires_at) > now,
                col(WorkflowRunState.fencing_token) == current_parent_fence,
            ]
            _append_goal_fence_condition(parent_conditions, parent)
            parent_update = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*parent_conditions)
                .values(
                    checkpoint_receipts_json=parent_checkpoints_json,
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(parent_update):
                raise DurableJobLeaseError("routine parent changed during publication adoption")

            child_conditions = [
                col(WorkflowRunState.run_identity) == child_job_id,
                col(WorkflowRunState.status) == child.status,
                col(WorkflowRunState.revision) == expected_child_revision,
                col(WorkflowRunState.parent_job_id) == parent_job_id,
                col(WorkflowRunState.parent_fencing_token) == expected_child_parent_fencing_token,
                col(WorkflowRunState.owner_kind) == "user",
                col(WorkflowRunState.owner_principal_id) == parent_owner_id,
                col(WorkflowRunState.session_id) == owner_session_id,
            ]
            _append_goal_fence_condition(child_conditions, child)
            if child.status == "blocked":
                child_conditions.extend(
                    (
                        col(WorkflowRunState.lease_owner).is_(None),
                        col(WorkflowRunState.lease_expires_at).is_(None),
                    )
                )
            else:
                child_conditions.extend(
                    (
                        col(WorkflowRunState.lease_owner) == child.lease_owner,
                        col(WorkflowRunState.lease_expires_at) == child.lease_expires_at,
                        col(WorkflowRunState.lease_expires_at) <= now,
                    )
                )
            child_update = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*child_conditions)
                .values(
                    status="blocked",
                    failure_reason="awaiting_publication_approval",
                    lease_owner=None,
                    lease_expires_at=None,
                    parent_fencing_token=current_parent_fence,
                    declared_authority_json=child_authority_json,
                    approval_context_json=approval_context_json,
                    authority_digest=_digest(rebound_child_authority),
                    checkpoint_receipts_json=child_checkpoints_json,
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(child_update):
                raise DurableJobLeaseError("routine publication child changed during adoption")

            refreshed_parent = await self._fetch(db, parent_job_id)
            refreshed_child = await self._fetch(db, child_job_id)
            db.expunge(refreshed_parent)
            db.expunge(refreshed_child)
            return _serialize(refreshed_parent), _serialize(refreshed_child)

    async def record_recovery_checkpoint(
        self,
        job_id: str,
        *,
        owner_kind: str,
        owner_principal_id: str,
        checkpoint_id: str,
        state: Any,
        checkpoint_payload: Any | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Append a checkpoint while an external effect is under recovery.

        Recovery runs deliberately have no worker lease.  This narrow seam is
        only for an authenticated owner recording evidence after an
        independent external readback; it cannot claim, dispatch, or resume a
        job.
        """
        if isinstance(checkpoint_id, str) and checkpoint_id.startswith("repository:"):
            raise DurableJobTransitionError("repository source checkpoints require their fixed capability writer")
        if not _text(checkpoint_id):
            raise ValueError("checkpoint_id is required")
        if not _text(owner_kind) or not _text(owner_principal_id):
            raise DurableJobLeaseError("recovery owner identity is required")
        async with self._session() as db:
            # Recovery checkpoints also perform a read-modify-write of the
            # bounded checkpoint history.  Serialize that transaction on
            # SQLite before the fail-closed reservation validator runs.
            bind = db.get_bind()
            if getattr(getattr(bind, "dialect", None), "name", "") == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, job_id)
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(run, "goal_id", None),
                goal_revision=getattr(run, "goal_revision", None),
                owner_kind=_text(getattr(run, "owner_kind", None)),
                owner_principal_id=getattr(run, "owner_principal_id", None),
                session_id=getattr(run, "session_id", None),
                authority=getattr(run, "declared_authority_json", None),
            )
            if (
                _text(getattr(run, "owner_kind", None)) != _text(owner_kind)
                or _text(getattr(run, "owner_principal_id", None)) != _text(owner_principal_id)
            ):
                raise DurableJobLeaseError("recovery owner does not match durable job owner")
            if run.status not in {"unknown_external_effect", "cost_liability", "blocked", "failed"}:
                raise DurableJobTransitionError(
                    f"recovery checkpoint not allowed from {run.status}"
                )
            if run.lease_owner or run.lease_expires_at:
                raise DurableJobLeaseError("recovery checkpoint requires an unleased job")
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            receipt = {
                "checkpoint_id": checkpoint_id,
                "state_digest": _digest(state),
                "state_keys": sorted(str(key) for key in state.keys()) if isinstance(state, dict) else [],
                "safe": True,
                "payload": _safe_structure(checkpoint_payload) if checkpoint_payload is not None else None,
                "recorded_at": _utc_now().isoformat(),
                "recovery_owner_kind": owner_kind,
                "recovery_owner_principal_id": owner_principal_id,
            }
            # The same fail-closed rule applies to owner-bound recovery
            # checkpoints.  Non-repair rows retain their legacy tolerant
            # history handling below.
            if self._repo_repair_claimed(run):
                self._repo_repair_reservation_state(run)
            existing = _json_load(run.checkpoint_receipts_json, [])
            existing = [
                item
                for item in existing
                if isinstance(item, dict) and item.get("checkpoint_id") != checkpoint_id
            ]
            existing.append(receipt)
            now = _utc_now()
            conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == run.status,
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.lease_owner).is_(None),
                col(WorkflowRunState.lease_expires_at).is_(None),
            ]
            await _verify_native_child_sql_scope(db, run)
            _append_parent_fence_condition(conditions, run, now=now)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(
                    checkpoint_receipts_json=_canonical(_github_recovery_history(run, existing, kind="checkpoint")),
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("job changed during recovery checkpoint")
            refreshed = await self._fetch(db, job_id)
            db.expunge(refreshed)
            return _serialize(refreshed, receipt={"kind": "recovery_checkpoint", "status": "recorded", **receipt})

    async def record_artifact(
        self,
        job_id: str,
        *,
        file_path: str,
        artifact_type: str = "workspace_file",
        content: str | bytes | None = None,
        owner: str | None = None,
        fencing_token: int | None = None,
        expected_revision: int | None = None,
        _repository_completion_witness=None,
    ) -> dict[str, Any]:
        """Persist an operator-safe artifact receipt.

        An ownerless, content-free receipt is allowed only in ``accepted``
        before execution is claimed. A leased/running job must supply the
        current lease owner and fencing token so a stale runner cannot append
        an artifact after restart recovery.
        """
        if _repository_completion_witness is not None:
            from src.workflows.repo_repair_source import (
                verify_recovered_repository_final_writer, capture_recovered_repository_final_writer)
        async with self._session() as db:
            run = await self._fetch(db, job_id)
            if _repository_completion_witness is not None:
                record = build_artifact_record(
                    file_path=file_path, artifact_type=artifact_type,
                    producer=run.job_kind, run_id=job_id,
                    session_id=run.session_id, content=content,
                )
            from src.workflows.general_task_guard import requires_native_writer, verify_native_writer
            if requires_native_writer(run):
                from src.workflows.general_task_guard import stage_native_journal
                await stage_native_journal(db, run)
            if requires_native_writer(run) or _repository_completion_witness is not None:
                await db.rollback()
                from src.work_board.repository import _begin_sqlite_immediate
                await _begin_sqlite_immediate(db)
                run = await self._fetch(db, job_id)
            if _repository_completion_witness is not None:
                await verify_recovered_repository_final_writer(self, db, run,
                    completion_witness=_repository_completion_witness, kind="artifact",
                    descriptor={"file_path": file_path, "artifact_type": artifact_type, "content": content})
            if requires_native_writer(run):
                await verify_native_writer(self, db, run,
                    _repository_completion_witness=_repository_completion_witness)
                from src.workflows.general_task_guard import check_native_writer_source
                await check_native_writer_source(db, run)
            if _deadline_expired(run):
                raise DurableJobTransitionError("job deadline has expired")
            if run.status in DURABLE_JOB_TERMINAL_STATUSES:
                raise DurableJobTransitionError(f"terminal job cannot record artifacts ({run.status})")
            lease_present = bool(run.lease_owner or run.lease_expires_at)
            if lease_present or run.status == "running":
                if owner is None or fencing_token is None:
                    raise DurableJobLeaseError("owner and fencing token are required for leased artifact writes")
                self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            elif owner is None and fencing_token is None:
                # The only ownerless path is a pre-execution receipt with no
                # content mutation.  Queued/failed/blocked rows need an
                # explicit owner even when they currently have no lease.
                if run.status != "accepted" or content is not None:
                    raise DurableJobLeaseError(
                        "owner and fencing token are required to alter artifact evidence"
                    )
            else:
                self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            if _repository_completion_witness is None:
                record = build_artifact_record(
                    file_path=file_path,
                    artifact_type=artifact_type,
                    producer=run.job_kind,
                    run_id=job_id,
                    session_id=run.session_id,
                    content=content,
                )
            receipt = {
                "artifact_id": record["artifact_id"],
                "artifact_type": record["artifact_type"],
                "file_path": record["file_path"],
                "producer": record["producer"],
                "content_sha256": record["content_sha256"],
                "size_bytes": record["size_bytes"],
                "exists": record["exists"],
                "recorded_at": _utc_now().isoformat(),
            }
            existing = _json_load(run.artifact_receipts_json, [])
            existing = [item for item in existing if isinstance(item, dict) and item.get("artifact_id") != receipt["artifact_id"]]
            existing.append(receipt)
            now = _utc_now()
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == run.status,
                col(WorkflowRunState.revision) == current_revision,
            ]
            if owner is not None:
                conditions.extend(
                    (
                        col(WorkflowRunState.lease_owner) == owner,
                        col(WorkflowRunState.fencing_token) == fencing_token,
                        col(WorkflowRunState.lease_expires_at) > now,
                    )
                )
            else:
                conditions.extend((col(WorkflowRunState.lease_owner).is_(None), col(WorkflowRunState.lease_expires_at).is_(None)))
            await _verify_native_child_sql_scope(db, run,
                _repository_completion_witness=_repository_completion_witness)
            _append_parent_fence_condition(conditions, run, now=now,
                _repository_completion_witness=_repository_completion_witness)
            result_update = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(
                    artifact_receipts_json=_canonical(_github_recovery_history(run, existing, kind="artifact")),
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(result_update):
                raise DurableJobLeaseError("stale job fencing token")
            refreshed = await self._fetch(db, job_id)
            if _repository_completion_witness is not None:
                await capture_recovered_repository_final_writer(self, db, refreshed,
                    completion_witness=_repository_completion_witness, kind="artifact")
            db.expunge(refreshed)
            return _serialize(refreshed, receipt={"kind": "artifact", "status": "recorded", **receipt})

    async def record_recovery_artifact(
        self,
        job_id: str,
        *,
        owner_kind: str,
        owner_principal_id: str,
        file_path: str,
        artifact_type: str = "workspace_file",
        content: str | bytes | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Persist an artifact after recovery readback, without a worker lease."""
        if not _text(owner_kind) or not _text(owner_principal_id):
            raise DurableJobLeaseError("recovery owner identity is required")
        async with self._session() as db:
            run = await self._fetch(db, job_id)
            from src.workflows.general_task_guard import requires_native_writer, verify_native_writer
            if requires_native_writer(run):
                raise DurableJobLeaseError("native general task recovery cannot adopt an unbound artifact")
            await _assert_canonical_goal_fence(
                db,
                goal_id=getattr(run, "goal_id", None),
                goal_revision=getattr(run, "goal_revision", None),
                owner_kind=_text(getattr(run, "owner_kind", None)),
                owner_principal_id=getattr(run, "owner_principal_id", None),
                session_id=getattr(run, "session_id", None),
                authority=getattr(run, "declared_authority_json", None),
            )
            if (
                _text(getattr(run, "owner_kind", None)) != _text(owner_kind)
                or _text(getattr(run, "owner_principal_id", None)) != _text(owner_principal_id)
            ):
                raise DurableJobLeaseError("recovery owner does not match durable job owner")
            if run.status not in {"unknown_external_effect", "cost_liability", "blocked", "failed"}:
                raise DurableJobTransitionError(f"recovery artifact not allowed from {run.status}")
            if run.lease_owner or run.lease_expires_at:
                raise DurableJobLeaseError("recovery artifact requires an unleased job")
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            record = build_artifact_record(
                file_path=file_path,
                artifact_type=artifact_type,
                producer=run.job_kind,
                run_id=job_id,
                session_id=run.session_id,
                content=content,
            )
            receipt = {
                "artifact_id": record["artifact_id"],
                "artifact_type": record["artifact_type"],
                "file_path": record["file_path"],
                "producer": record["producer"],
                "content_sha256": record["content_sha256"],
                "size_bytes": record["size_bytes"],
                "exists": record["exists"],
                "recorded_at": _utc_now().isoformat(),
                "recovery_owner_kind": owner_kind,
                "recovery_owner_principal_id": owner_principal_id,
            }
            existing = _json_load(run.artifact_receipts_json, [])
            existing = [
                item
                for item in existing
                if isinstance(item, dict) and item.get("artifact_id") != receipt["artifact_id"]
            ]
            existing.append(receipt)
            now = _utc_now()
            conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == run.status,
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.lease_owner).is_(None),
                col(WorkflowRunState.lease_expires_at).is_(None),
            ]
            await _verify_native_child_sql_scope(db, run)
            _append_parent_fence_condition(conditions, run, now=now)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(
                    artifact_receipts_json=_canonical(_github_recovery_history(run, existing, kind="artifact")),
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("job changed during recovery artifact write")
            refreshed = await self._fetch(db, job_id)
            db.expunge(refreshed)
            return _serialize(refreshed, receipt={"kind": "recovery_artifact", "status": "recorded", **receipt})

    async def inspect_github_capacity_close(self, job_id, *, request, principal, root, native_kind):
        """Inspect one pending close in a single canonical read snapshot.

        Monotonic revision/fence supersession proves that this exact old CAS
        cannot apply. A matching snapshot alone proves nothing about an
        in-flight request, so it remains inconclusive. No GET/provider/file
        work, mutation or new idempotency ledger occurs in this transaction.
        """
        from src.db.models import GitHubFollowthroughConnection, OperatorSession
        from src.extensions.github_capacity_closure import public_closure
        from src.extensions.github_consent import live_operator, utc
        from src.extensions.github_recovery import KINDS, job_binding
        from src.work_board.repository import _begin_read_snapshot
        await live_operator(principal, root)
        if native_kind not in KINDS:
            raise DurableJobTransitionError("GitHub pending close kind invalid")
        body = request.model_dump(mode="json")
        request_digest = _digest(body)
        async with self._session() as db:
            await _begin_read_snapshot(db)
            run = await self._fetch(db, job_id, allow_closed=True)
            if run.job_kind != native_kind or run.owner_kind != "user" or run.owner_principal_id != principal or run.operator_session_id != root:
                raise DurableJobLeaseError("GitHub pending close original owner/root mismatch")
            session = await db.get(OperatorSession, root)
            now = _utc_now()
            if session is None or session.principal_id != principal or session.revoked_at is not None or session.replaced_by_id is not None or session.is_bearer_tombstone or utc(session.idle_expires_at) <= now or utc(session.absolute_expires_at) <= now:
                raise DurableJobLeaseError("GitHub pending close original root dead")
            authority = _json_load(run.declared_authority_json, {})
            original = authority.get("github_consent") if isinstance(authority, dict) else None
            if _digest(authority) != run.authority_digest or not isinstance(original, dict) or original.get("owner_principal_id") != principal or original.get("consent_root_id") != root:
                raise DurableJobLeaseError("GitHub pending close immutable binding invalid")
            connection = await db.get(GitHubFollowthroughConnection, original.get("connection_id"))
            state = "inconclusive"
            closure = None
            if run.github_capacity_closure_json:
                history = _json_load(run.github_capacity_closure_json, {})
                valid = isinstance(history, dict) and history.get("history_digest") == _digest({key: value for key, value in history.items() if key != "history_digest"})
                binding = history.get("binding") if isinstance(history, dict) else None
                if valid and isinstance(binding, dict) and binding.get("original_write_binding") == original and binding.get("job") == job_binding(run) and history.get("native_kind") == native_kind and history.get("observation_only") is True:
                    if history.get("request") == body and history.get("request_digest") == request_digest:
                        state = "applied"
                        closure = public_closure(run.github_capacity_closure_json)
                    else:
                        # The permanent old-job write fence makes every
                        # different close body permanently non-applicable.
                        state = "permanently_stale_not_applied"
            elif connection is not None and connection.owner_principal_id == principal and connection.repository == original.get("repository"):
                if run.revision > request.expected_job_revision or connection.revision > request.expected_connection_revision or connection.active_fence > request.expected_connection_fence:
                    state = "permanently_stale_not_applied"
            projection = _serialize(run)
            projection["pending_capacity_close"] = {
                "state": state, "job_id": job_id, "job_revision": run.revision,
                "request": request.model_dump(mode="json", exclude_none=True),
                "request_digest": request_digest, "closure": closure,
            }
            return projection

    async def get_github_capacity_closure(self, job_id, *, request, principal, root):
        """Exact lost-response lookup; no provider or reservation contact."""
        from src.extensions.github_consent import live_operator
        from src.extensions.github_recovery import check_binding
        await live_operator(principal, root)
        async with self._session() as db:
            run = await self._fetch(db, job_id, allow_closed=True)
            if run.owner_kind != "user" or run.owner_principal_id != principal or run.operator_session_id != root:
                raise DurableJobLeaseError("GitHub closure original owner/root mismatch")
            if not run.github_capacity_closure_json:
                return None
            existing = _json_load(run.github_capacity_closure_json, {})
            body = request.model_dump(mode="json")
            if existing.get("history_digest") != _digest({key: value for key, value in existing.items() if key != "history_digest"}) or existing.get("request") != body or existing.get("request_digest") != _digest(body):
                raise DurableJobIdempotencyConflict("GitHub capacity already differently closed")
            await check_binding(db, run, existing["binding"], reserved=None, board=False, ignore_read_revision=True)
            db.expunge(run)
            return _serialize(run, receipt={"kind": "github_capacity_closure", "status": "already_recorded", "closure_id": existing["closure_id"], "observation_only": True})

    async def record_github_capacity_closure(self, job_id, *, request, read_authority, proof):
        """Receipt-only closure and exact reservation CAS in one short session.

        The caller holds the private producer guard through commit. All GET,
        authentication, terminal inspection and private bytes work precedes
        BEGIN IMMEDIATE. The old effect/Goal/finance/outcome fields are intact.
        """
        from src.extensions.github_capacity_closure import (_CompleteClosureProof,
            _CLOSURE_SEAL, PublicationCloseRequest, LegacyCloseRequest,
            original_effects, effect_identity)
        from src.extensions.github_consent import GitHubReadbackAuthority, GitHubVerifiedReadback
        from src.extensions.github_recovery import check_binding
        from src.db.models import GitHubFollowthroughConnection
        from src.workflows.repo_publication import write_file, read_file
        import time
        import uuid
        if type(proof) is not _CompleteClosureProof or proof._seal is not _CLOSURE_SEAL or type(read_authority) is not GitHubReadbackAuthority or read_authority.job_id != job_id:
            raise DurableJobLeaseError("protected complete GitHub closure proof required")
        expected_type = PublicationCloseRequest if proof.original_job.get("job_kind") == "engineering.repo-publication.v1" else LegacyCloseRequest
        if type(request) is not expected_type or proof.original_job.get("job_id") != job_id:
            raise DurableJobLeaseError("fixed GitHub closure request kind required")
        await read_authority.validate()
        originals = original_effects(proof.original_job)
        remote = [item for item in originals if item.get("effect_type") != "repo_publication_local_producer"]
        verified = {}
        for actual, identity in proof.positive_gets:
            if type(actual) is not GitHubVerifiedReadback or identity.get("effect_id") in verified or not actual.validates(read_authority,
                {"readback_path": actual.readback_path, "payload_sha256": actual.payload_sha256}, identity, max_age_seconds=120) or actual.canonical_binding != proof.binding:
                raise DurableJobLeaseError("GitHub closure actual semantic GET set invalid")
            verified[identity["effect_id"]] = identity
        if set(verified) != {item["effect_id"] for item in remote} or any(verified.get(item["effect_id"]) != effect_identity(proof.original_job, item) for item in remote):
            raise DurableJobLeaseError("GitHub closure complete intent proof missing")
        if expected_type is PublicationCloseRequest and not isinstance(proof.producer, dict):
            raise DurableJobLeaseError("GitHub closure actual producer terminal required")
        if time.monotonic() >= proof.deadline:
            raise DurableJobLeaseError("GitHub closure whole-operation deadline expired")
        request_body = request.model_dump(mode="json")
        request_digest = _digest(request_body)
        closure_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"seraph:github-capacity-close:{job_id}:{read_authority.root}:{request_digest}"))
        closed_at = _utc_now().isoformat()
        get_set = [{"identity": identity, "path": actual.readback_path,
            "raw_payload_sha256": actual.payload_sha256, "semantic_payload_sha256": actual.semantic_payload_sha256}
            for actual, identity in proof.positive_gets]
        value = {"schema": "seraph.github-capacity-closure.v1", "closure_id": closure_id,
            "job_id": job_id, "native_kind": proof.original_job["job_kind"],
            "closed_at": closed_at, "observation_only": True, "learning": "no_learning",
            "job_status": proof.original_job["status"], "original_job_revision": request.expected_job_revision,
            "request_digest": request_digest, "idempotency_key": request.idempotency_key,
            "effect_inventory_sha256": proof.effect_inventory_sha256,
            "positive_get_set_sha256": _digest(get_set), "positive_get_count": len(get_set),
            "producer": proof.producer, "window": proof.window}
        content = _canonical(value).encode()
        if len(content) > 256 * 1024:
            raise ValueError("GitHub closure private artifact bounds invalid")
        sha = hashlib.sha256(content).hexdigest()
        path = f"artifacts/github-capacity-closures/{job_id}/{sha}.json"
        write_file(path, content)
        if read_file(path, maximum=256 * 1024) != content:
            raise ValueError("GitHub closure private bytes readback failed")
        record = build_artifact_record(file_path=path, artifact_type="github_capacity_closure",
            producer=proof.original_job["job_kind"], run_id=job_id,
            session_id=proof.original_job["session_id"], content=content)
        closure = {**value, "artifact_id": record["artifact_id"], "artifact_sha256": sha,
            "positive_gets": get_set,
            "artifact_path": path, "binding": proof.binding, "request": request_body}
        closure["history_digest"] = _digest(closure)
        if len(_canonical(closure).encode()) > 4 * 1024 * 1024:
            raise DurableJobLeaseError("GitHub closure canonical proof set bounds invalid")
        async with self._session() as db:
            if getattr(getattr(db.get_bind(), "dialect", None), "name", "") == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, job_id, allow_closed=True)
            if run.github_capacity_closure_json:
                existing = _json_load(run.github_capacity_closure_json, {})
                if existing.get("history_digest") != _digest({key: value for key, value in existing.items() if key != "history_digest"}) or existing.get("request_digest") != request_digest or existing.get("request") != request_body:
                    raise DurableJobIdempotencyConflict("GitHub capacity already differently closed")
                await check_binding(db, run, existing["binding"], reserved=None, board=False, ignore_read_revision=True)
                return _serialize(run, receipt={"kind": "github_capacity_closure", "status": "already_recorded", "closure_id": existing["closure_id"]})
            connection = await check_binding(db, run, proof.binding)
            if run.status not in {"unknown_external_effect", "blocked", "failed"} or run.lease_owner or run.lease_expires_at:
                raise DurableJobLeaseError("GitHub capacity close requires an unleased recovery job")
            if type(request.expected_job_revision) is not int or run.revision != request.expected_job_revision or proof.binding["minted_job_revision"] != run.revision or run.revision != proof.original_job["revision"] or request.expected_connection_revision != connection.revision or request.expected_connection_fence != connection.active_fence:
                raise DurableJobLeaseError("GitHub closure exact revisions/fence changed")
            if _digest(_effect_ledger_or_raise(run.effect_receipts_json)) != proof.effect_inventory_sha256 or time.monotonic() >= proof.deadline:
                raise DurableJobLeaseError("GitHub closure inventory or deadline changed")
            if proof.producer is not None:
                admission = next((item.get("payload") for item in _json_load(run.checkpoint_receipts_json, []) if item.get("checkpoint_id") == "publication_supervisor_admission"), None)
                if admission != proof.producer["canonical_admission"]:
                    raise DurableJobLeaseError("GitHub closure canonical supervisor admission changed")
            artifact = {key: record[key] for key in ("artifact_id", "artifact_type", "file_path", "producer", "content_sha256", "size_bytes", "exists")}
            artifact["recorded_at"] = closed_at
            artifacts = _json_load(run.artifact_receipts_json, []) + [artifact]
            checkpoint = {"checkpoint_id": "github_capacity_closed:" + closure_id, "safe": True, "recorded_at": closed_at,
                "payload": {"closure_id": closure_id, "artifact_id": record["artifact_id"], "artifact_sha256": sha,
                    "request_digest": request_digest, "permanent_execution_fence": True, "observation_only": True}}
            checkpoints = _json_load(run.checkpoint_receipts_json, []) + [checkpoint]
            updated = await db.execute(update(WorkflowRunState).execution_options(synchronize_session=False).where(
                col(WorkflowRunState.run_identity) == job_id, col(WorkflowRunState.revision) == run.revision,
                col(WorkflowRunState.status) == run.status, col(WorkflowRunState.lease_owner).is_(None),
                col(WorkflowRunState.lease_expires_at).is_(None), col(WorkflowRunState.github_capacity_closure_json).is_(None)).values(
                    github_capacity_closure_json=_canonical(closure), artifact_receipts_json=_canonical(_github_recovery_history(run, artifacts, kind="artifact")),
                    checkpoint_receipts_json=_canonical(_github_recovery_history(run, checkpoints, kind="checkpoint")), revision=WorkflowRunState.revision+1))
            released = await db.execute(update(GitHubFollowthroughConnection).execution_options(synchronize_session=False).where(
                GitHubFollowthroughConnection.id == connection.id, GitHubFollowthroughConnection.owner_principal_id == read_authority.principal,
                GitHubFollowthroughConnection.repository == connection.repository, GitHubFollowthroughConnection.vault_key == connection.vault_key,
                GitHubFollowthroughConnection.revision == request.expected_connection_revision,
                GitHubFollowthroughConnection.active_job_id == job_id,
                GitHubFollowthroughConnection.active_fence == request.expected_connection_fence).values(active_job_id=None))
            if not _rowcount_is_one(updated) or not _rowcount_is_one(released):
                raise DurableJobLeaseError("GitHub closure atomic reservation CAS changed")
            refreshed = await self._fetch(db, job_id, allow_closed=True)
            db.expunge(refreshed)
            return _serialize(refreshed, receipt={"kind": "github_capacity_closure", "status": "recorded", "closure_id": closure_id, "observation_only": True})

    async def record_github_recovery_observation(
        self, job_id: str, *, read_authority, verified_readback,
        expected_revision: int, expected_attempt_count: int,
        expected_authority_digest: str, effect_id: str, effect_type: str,
        target_path: str, target_digest: str, adapter_idempotency_key: str | None,
        readback_id: str, verified_at: str, artifact_content: bytes,
        artifact_sha256: str,
    ) -> dict[str, Any]:
        """Append verified GitHub evidence without adopting changed Goal authority.

        This seam cannot contact a provider, resume, release a reservation, or
        finalize a job. Original effects remain intact; the appended readback
        links to one exact already-contacted effect. General lifecycle and
        artifact APIs keep their existing Goal fences.
        """
        from src.extensions.github_consent import GitHubReadbackAuthority, GitHubClosedReadbackAuthority, GitHubVerifiedReadback
        closed_read = type(read_authority) is GitHubClosedReadbackAuthority
        if type(read_authority) not in {GitHubReadbackAuthority, GitHubClosedReadbackAuthority} or read_authority.job_id != job_id:
            raise DurableJobLeaseError("canonical GitHub readback authority required")
        if type(artifact_content) is not bytes or not 1 <= len(artifact_content) <= 256 * 1024:
            raise ValueError("GitHub observation artifact bounds invalid")
        if re.fullmatch(r"[0-9a-f]{64}", artifact_sha256 or "") is None or hashlib.sha256(artifact_content).hexdigest() != artifact_sha256:
            raise ValueError("GitHub observation artifact digest invalid")
        try:
            observation = json.loads(artifact_content)
            verified = datetime.fromisoformat(verified_at.replace("Z", "+00:00"))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("GitHub observation schema invalid") from exc
        expected = {"schema": "seraph.github-effect-observation.v1", "job_id": job_id,
            "attempt_count": expected_attempt_count, "authority_digest": expected_authority_digest,
            "effect_id": effect_id, "effect_type": effect_type, "target_path": target_path,
            "target_digest": target_digest, "adapter_idempotency_key": adapter_idempotency_key,
            "readback_id": readback_id, "verified_at": verified_at}
        if not isinstance(observation, dict) or set(observation) != set(expected) | {"remote_readback"} or any(observation.get(key) != value for key, value in expected.items()) or not isinstance(observation["remote_readback"], dict):
            raise ValueError("GitHub observation schema or identity invalid")
        identity = {key: expected[key] for key in ("job_id", "attempt_count", "authority_digest", "effect_id", "effect_type", "target_path", "target_digest", "adapter_idempotency_key")}
        if type(verified_readback) is not GitHubVerifiedReadback or not verified_readback.validates(read_authority, observation["remote_readback"], identity):
            raise ValueError("GitHub observation actual adapter GET proof invalid")
        if not readback_id or len(readback_id) > 200 or verified.tzinfo is None or verified > _utc_now() or (_utc_now()-verified).total_seconds() > 300:
            raise ValueError("GitHub observation verification identity invalid")
        await read_authority.validate()
        # All private filesystem work and authentication precedes the write
        # transaction. A staged immutable orphan is harmless on CAS failure.
        from src.workflows.repo_publication import write_file, read_file
        from src.extensions.github_recovery import check_binding, check_closed_binding
        binding = verified_readback.canonical_binding
        if binding.get("minted_job_revision") != expected_revision:
            raise DurableJobLeaseError("GitHub observation protected mint revision changed")
        file_path = f"artifacts/github-observations/{job_id}/{artifact_sha256}.json"
        write_file(file_path, artifact_content)
        if read_file(file_path, maximum=256 * 1024) != artifact_content:
            raise ValueError("GitHub observation private artifact readback failed")
        record = build_artifact_record(file_path=file_path, artifact_type="github_recovery_observation",
            producer=read_authority.capability, run_id=job_id,
            session_id=binding["job"]["session_id"], content=artifact_content)
        async with self._session() as db:
            if getattr(getattr(db.get_bind(), "dialect", None), "name", "") == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, job_id, allow_closed=closed_read)
            if closed_read:
                await check_closed_binding(db, run, read_authority, binding=binding)
            else:
                await check_binding(db, run, binding)
            if not verified_readback.validates(read_authority, observation["remote_readback"], identity):
                raise DurableJobLeaseError("GitHub observation protected proof expired or changed")
            if run.github_capacity_closure_json and not closed_read:
                raise DurableJobLeaseError("GitHub capacity is permanently closed")
            allowed_types = {
                "github_followthrough_v1": {"github_publication"},
                "engineering.repo-publication.v1": {"repo_publication_branch", "repo_publication_pr", "repo_publication_commit", "repo_publication_tree"},
            }
            known_blob = run.job_kind == "engineering.repo-publication.v1" and re.fullmatch(r"repo_publication_blob_[0-9a-f]{16}", effect_type or "") is not None
            if run.job_kind not in allowed_types or read_authority.capability != run.job_kind or (effect_type not in allowed_types[run.job_kind] and not known_blob):
                raise DurableJobTransitionError("GitHub observation capability or effect invalid")
            if run.owner_kind != "user" or run.owner_principal_id != read_authority.principal or run.operator_session_id != read_authority.root:
                raise DurableJobLeaseError("GitHub observation original owner/root mismatch")
            if run.status not in {"unknown_external_effect", "cost_liability", "blocked", "failed"} or run.lease_owner or run.lease_expires_at:
                raise DurableJobLeaseError("GitHub observation requires an unleased recovery job")
            if type(expected_revision) is not int or _revision(run) != expected_revision or type(expected_attempt_count) is not int or run.attempt_count != expected_attempt_count or run.authority_digest != expected_authority_digest:
                raise DurableJobLeaseError("GitHub observation job revision/attempt/authority changed")
            authority = _json_load(run.declared_authority_json, {})
            if authority.get("github_consent") != read_authority.original_binding:
                raise DurableJobLeaseError("GitHub observation original connection binding changed")
            effects = _effect_ledger_or_raise(run.effect_receipts_json)
            prior = next((item for item in effects if item.get("effect_id") == effect_id), None)
            if not prior or prior.get("effect_type") != effect_type or prior.get("target_path") != target_path or prior.get("target_digest") != target_digest or prior.get("adapter_idempotency_key") != adapter_idempotency_key or (prior.get("status") not in UNRESOLVED_EFFECT_STATUSES and not closed_read):
                raise DurableJobIdempotencyConflict("GitHub observation prior contacted effect missing or changed")
            if closed_read:
                history = _json_load(run.github_capacity_closure_json, {})
                if not any(item.get("identity") == identity and item.get("path") == verified_readback.readback_path for item in history.get("positive_gets", [])):
                    raise DurableJobLeaseError("GitHub closed observation original positive effect missing")
            prefix = "/repos/" + str(read_authority.original_binding.get("repository") or "") + "/"
            if not target_path.startswith(prefix) or re.fullmatch(r"[0-9a-f]{64}", target_digest or "") is None:
                raise ValueError("GitHub observation target invalid")
            observation_id = effect_id + ":observation:" + artifact_sha256[:16]
            repeated = next((item for item in effects if item.get("effect_id") == observation_id), None)
            if repeated:
                if repeated.get("content_sha256") != artifact_sha256:
                    raise DurableJobIdempotencyConflict("GitHub observation id already bound")
                return _serialize(run, receipt={"kind": "github_recovery_observation", "observation_only": True, "status": "already_recorded"})
            recorded_at = _utc_now().isoformat()
            artifact = {key: record[key] for key in ("artifact_id", "artifact_type", "file_path", "producer", "content_sha256", "size_bytes", "exists")}
            artifact["recorded_at"] = recorded_at
            effects.append({"effect_id": observation_id, "receipt_kind": "readback", "effect_type": effect_type,
                "target_path": target_path, "target_digest": target_digest, "adapter_idempotency_key": adapter_idempotency_key,
                "status": "succeeded", "content_sha256": artifact_sha256, "readback_id": readback_id,
                "verified_at": verified_at, "recorded_at": recorded_at,
                "details": {"observation_only": True, "original_effect_id": effect_id, "artifact_id": record["artifact_id"]}})
            checkpoints = _json_load(run.checkpoint_receipts_json, [])
            checkpoints.append({"checkpoint_id": observation_id, "safe": True, "recorded_at": recorded_at,
                "payload": {"observation_only": True, "original_effect_id": effect_id,
                    "readback_id": readback_id, "content_sha256": artifact_sha256, "artifact_id": record["artifact_id"]}})
            artifacts = _json_load(run.artifact_receipts_json, [])
            artifacts.append(artifact)
            # The protected envelope is never supplied through an API. Its
            # exact effect readback is derived from the actual adapter seal.
            protected = {"schema": "seraph.github-read-revision-receipt.v1",
                "observation_id": observation_id,
                "observation_artifact_id": record["artifact_id"],
                "observation_artifact_sha256": artifact_sha256,
                "receipt_id": "github-read:" + _digest({"job": job_id, "readback": readback_id, "artifact": artifact_sha256}),
                "public_capability": "work.github-followthrough.v1" if run.job_kind == "github_followthrough_v1" else run.job_kind,
                "binding": binding, "registered_job_revision": expected_revision + 1,
                "readback_path": verified_readback.readback_path,
                "raw_payload_sha256": verified_readback.payload_sha256,
                "semantic_payload_sha256": verified_readback.semantic_payload_sha256,
                "effect_identity": identity,
                "effect_readback": {"effect_id": effect_id, "effect_type": effect_type,
                    "target_path": target_path, "target_digest": target_digest,
                    "adapter_idempotency_key": adapter_idempotency_key,
                    "readback_id": readback_id, "verified_at": verified_at,
                    "content_sha256": verified_readback.semantic_payload_sha256}}
            protected["receipt_digest"] = _digest(protected)
            observation_history = _json_load(run.github_read_observation_history_json, [])
            if not isinstance(observation_history, list) or len(observation_history) >= 4096:
                raise DurableJobLeaseError("GitHub protected observation history bounds invalid")
            observation_history = observation_history + [protected]
            history_json = _canonical(observation_history)
            if len(history_json.encode()) > 4 * 1024 * 1024:
                raise DurableJobLeaseError("GitHub protected observation history bytes invalid")
            updated = await db.execute(update(WorkflowRunState).execution_options(synchronize_session=False).where(
                col(WorkflowRunState.run_identity) == job_id, col(WorkflowRunState.revision) == expected_revision,
                col(WorkflowRunState.status) == run.status, col(WorkflowRunState.lease_owner).is_(None),
                col(WorkflowRunState.lease_expires_at).is_(None)).values(
                    effect_receipts_json=_canonical(_job_effect_ledger(run, effects)),
                    checkpoint_receipts_json=_canonical(_github_recovery_history(run, checkpoints, kind="checkpoint")),
                    artifact_receipts_json=_canonical(_github_recovery_history(run, artifacts, kind="artifact")),
                    github_read_observation_history_json=history_json,
                    github_read_revision_json=run.github_read_revision_json if closed_read else _canonical(protected), revision=WorkflowRunState.revision+1))
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("GitHub observation CAS changed")
            try:
                await _assert_canonical_goal_fence(db, goal_id=run.goal_id,
                    goal_revision=run.goal_revision, owner_kind=run.owner_kind,
                    owner_principal_id=run.owner_principal_id, session_id=run.session_id,
                    authority=run.declared_authority_json)
                goal_matches = True
            except DurableJobTransitionError:
                goal_matches = False
            if closed_read:
                goal_matches = False
            refreshed = await self._fetch(db, job_id, allow_closed=closed_read)
            db.expunge(refreshed)
            return _serialize(refreshed, receipt={"kind": "github_recovery_observation", "observation_only": True,
                "current_goal_matches": goal_matches, "blocked_current_goal": not goal_matches,
                "capacity_closed": closed_read,
                "artifact_id": record["artifact_id"], "content_sha256": artifact_sha256})

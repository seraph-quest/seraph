"""Physical cleanup, observation, admission, and read operations for durable jobs.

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


class _DurableJobAdmissionMixin(_DurableJobHost):
    async def reserve_native_physical_resource(
        self, binding: NativePhysicalCleanupBinding, *, witness: dict[str, Any],
        current_owner, authenticated_token_hash: str,
    ) -> dict[str, Any]:
        """Persist typed original provenance through normal execution fences."""
        if type(binding) is not NativePhysicalCleanupBinding:
            raise DurableJobTransitionError("native physical reservation binding is invalid")
        payload = {"binding": native_physical_cleanup_binding_payload(binding), "witness": witness}
        return await self.record_checkpoint(binding.job_id,
            checkpoint_id="native-physical-resource-reservation", state=payload, checkpoint_payload=payload,
            owner=binding.lease_owner, fencing_token=binding.fencing_token,
            expected_revision=binding.expected_revision,
            native_physical_reservation=(binding, current_owner, authenticated_token_hash))

    async def record_native_physical_cleanup(
        self, binding: NativePhysicalCleanupBinding, *, current_owner,
        authenticated_token_hash: str,
        proof_kind: str,
        cleanup_owner: ConnectedSourcePhysicalCleanupOwner | BrowserPhysicalCleanupOwner,
    ) -> dict[str, Any]:
        """Release exact native physical capacity without reconciling effects.

        Fixed resource owners retain the physical lock while their callback
        checks actual teardown. Pointer changes compose in this writer; external
        locks may be released only after this transaction returns committed.
        Original Root/Goal validity is deliberately irrelevant to negative local
        cleanup. Their immutable provenance and current bearer ownership are not.
        """
        from src.db.models import OperatorIdentity, OperatorSession

        if (type(binding) is not NativePhysicalCleanupBinding
            or type(binding.expected_revision) is not int or binding.expected_revision < 1
            or type(binding.attempt_count) is not int or binding.attempt_count < 1
            or type(binding.fencing_token) is not int or binding.fencing_token < 1
            or not isinstance(authenticated_token_hash, str) or not authenticated_token_hash):
            raise DurableJobTransitionError("native physical cleanup binding is invalid")
        async with self._session() as db:
            if db.get_bind().dialect.name == "sqlite":
                await db.execute(text("BEGIN IMMEDIATE"))
            run = await self._fetch(db, binding.job_id)
            kinds = {"connection_source_sync": "connection-sync-v1", "browser_interact_v2": "2", "forgejo_form_transaction_v1":"1"}
            eligible = {"connection_source_sync": {"running", "unknown_external_effect", "cost_liability", "failed", "succeeded"},
                        "browser_interact_v2": {"running", "unknown_external_effect", "cost_liability"},
                        "forgejo_form_transaction_v1": {"running", "unknown_external_effect", "cost_liability"}}
            expected = native_physical_cleanup_binding_payload(binding)
            actual = {
                "job_id": run.run_identity, "original_owner_principal_id": run.owner_principal_id,
                "original_operator_session_id": run.operator_session_id,
                "original_session_id": run.session_id, "input_digest": run.input_digest,
                "authority_digest": run.authority_digest, "run_fingerprint": run.run_fingerprint,
                "attempt_count": run.attempt_count, "lease_owner": binding.lease_owner,
                "fencing_token": run.fencing_token, "resource_claim": binding.resource_claim,
                "witness_digest": binding.witness_digest,
            }
            authority = _json_load(run.declared_authority_json, {})
            if (run.job_kind not in kinds or run.capability_version != kinds[run.job_kind]
                or run.owner_kind != "user" or actual != expected
                or run.status not in eligible.get(run.job_kind, set())
                or run.operator_session_id != run.session_id
                or _revision(run) != binding.expected_revision
                or run.lease_owner not in {None, binding.lease_owner}
                or not binding.lease_owner or not binding.run_fingerprint
                or not isinstance(authority, dict) or _digest(authority) != run.authority_digest
                or authority.get("principal") != run.owner_principal_id
                or authority.get("session_id") != run.operator_session_id
                or authority.get("goal_id") != run.goal_id or authority.get("goal_revision") != run.goal_revision
                or _json_load(run.resource_claims_json, []) != [binding.resource_claim]):
                raise DurableJobLeaseError("native original physical reservation changed")
            if (run.job_kind == "browser_interact_v2" and
                (binding.resource_claim != "browser-task-lane" or authority.get("capability_id") != "browser.interact.v2")):
                raise DurableJobTransitionError("native browser cleanup kind changed")
            if (run.job_kind == "forgejo_form_transaction_v1" and
                (binding.resource_claim != "browser-task-lane" or authority.get("capability_id") != "browser.forgejo-forms.v1")):
                raise DurableJobTransitionError("native Forgejo form cleanup kind changed")
            if (run.job_kind == "connection_source_sync" and
                (binding.resource_claim != "connection-sync:" + str(authority.get("connection_id", ""))
                 or authority.get("capability_id") not in {"mail.messages.read", "calendar.events.read"})):
                raise DurableJobTransitionError("native source cleanup kind changed")
            current = await db.get(OperatorSession, current_owner.session_id)
            original = await db.get(OperatorSession, binding.original_operator_session_id)
            now = _utc_now()
            if (current is None or current.principal_id != current_owner.principal_id
                or current.token_hash != authenticated_token_hash or current.revoked_at is not None
                or current.replaced_by_id is not None or current.is_bearer_tombstone
                or (current_idle := _as_utc(current.idle_expires_at)) is None or current_idle <= now
                or (current_abs := _as_utc(current.absolute_expires_at)) is None or current_abs <= now
                or original is None or original.principal_id != binding.original_owner_principal_id
                or not original.operator_identity_id or original.operator_identity_id != current.operator_identity_id):
                raise DurableJobTransitionError("native cleanup authenticated operator changed")
            identity = await db.get(OperatorIdentity, original.operator_identity_id)
            if identity is None or identity.revoked_at is not None:
                raise DurableJobTransitionError("native cleanup stable operator is unavailable")
            history = _json_load(run.checkpoint_receipts_json, None)
            if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
                raise DurableJobTransitionError("native physical journal is malformed")
            reservations = [item for item in history if item.get("checkpoint_id") == "native-physical-resource-reservation"]
            if len(reservations) != 1:
                raise DurableJobTransitionError("native original physical reservation is missing")
            reservation = reservations[0].get("payload")
            if (not isinstance(reservation, dict) or set(reservation) != {"binding", "witness"}
                or reservation["binding"] != expected or not isinstance(reservation["witness"], dict)
                or _digest(reservation["witness"]) != binding.witness_digest
                or reservations[0].get("fencing_token") != binding.fencing_token
                or reservations[0].get("safe") is not True
                or reservations[0].get("state_digest") != _digest(reservation)):
                raise DurableJobTransitionError("native original physical witness changed")
            _native_physical_witness(run.job_kind, reservation["witness"], binding)
            # A well-formed empty ledger remains none, never settlement proof.
            effect_state = native_external_effect_state(run)
            platform = reservation["witness"]["platform" if run.job_kind == "connection_source_sync" else "boot_platform"]
            allowed = {"owned_positive_close", platform + "_boot_changed"}
            if run.job_kind == "connection_source_sync":
                allowed.add("positive_process_death")
                if type(cleanup_owner) is not ConnectedSourcePhysicalCleanupOwner or not callable(cleanup_owner.release_pointer):
                    raise DurableJobTransitionError("native source cleanup owner is required")
            elif type(cleanup_owner) is not BrowserPhysicalCleanupOwner:
                raise DurableJobTransitionError("native browser cleanup owner is required")
            else:
                allowed.add("owned_no_child")
            if proof_kind == "owned_no_child" and effect_state != "none":
                raise DurableJobTransitionError("native prechild cleanup has contact evidence")
            if not isinstance(proof_kind, str) or proof_kind not in allowed or not callable(cleanup_owner.verify_cleanup):
                raise DurableJobTransitionError("native physical proof kind is invalid")
            receipt = {"kind": "native_physical_cleanup", "scope": "physical_cleanup_only",
                       "witness_digest": binding.witness_digest, "proof_kind": proof_kind,
                       "binding_digest": _digest(expected), "no_learning": True}
            prior = [item for item in history if item.get("checkpoint_id") == "native-physical-resource-cleanup"]
            if prior:
                if (len(prior) != 1 or prior[0].get("payload") != receipt or prior[0].get("safe") is not True
                    or prior[0].get("state_digest") != _digest(receipt) or prior[0].get("fencing_token") != binding.fencing_token):
                    raise DurableJobTransitionError("native physical cleanup replay changed")
                return {"job_id": binding.job_id, "revision": _revision(run),
                        "status": run.status, "receipt": {**receipt, "deduped": True}}
            # Fixed owners do only bounded local/DB rechecks here. Actual task
            # awaiting and lane acquisition complete before entering this writer.
            proof = await cleanup_owner.verify_cleanup(db, run, reservation)
            if (type(proof) is not NativePhysicalCleanupProof or proof.witness_digest != binding.witness_digest
                or proof.proof_kind != proof_kind or type(proof.succeeded_adoption_verified) is not bool
                or proof.succeeded_adoption_verified is not (run.job_kind == "connection_source_sync" and run.status == "succeeded")):
                raise DurableJobTransitionError("native positive physical cleanup is unproven")
            checkpoint = {"checkpoint_id": "native-physical-resource-cleanup", "safe": True,
                          "fencing_token": binding.fencing_token, "recorded_at": now.isoformat(),
                          "state_digest": _digest(receipt), "payload": receipt}
            history.append(checkpoint)
            changed = await db.execute(update(WorkflowRunState).where(
                col(WorkflowRunState.id) == run.id, col(WorkflowRunState.revision) == binding.expected_revision,
                col(WorkflowRunState.fencing_token) == binding.fencing_token,
                col(WorkflowRunState.attempt_count) == binding.attempt_count,
            ).values(checkpoint_receipts_json=_canonical(_bounded_checkpoint_receipts(history)), revision=WorkflowRunState.revision + 1))
            if changed.rowcount != 1:
                raise DurableJobLeaseError("native physical cleanup CAS is stale")
            if type(cleanup_owner) is ConnectedSourcePhysicalCleanupOwner:
                await cleanup_owner.release_pointer(db, run)
            await db.commit()
            return {"job_id": binding.job_id, "revision": binding.expected_revision + 1,
                    "status": run.status, "receipt": receipt}

    async def complete_mail_observation_in_session(
        self, db, run, *, owner: str, fencing_token: int, observation: Mapping[str, Any],
    ) -> None:
        """Compose fixed readonly Mail recovery with its original-row CAS.

        The Mail writer validates original provenance and current Root in the
        same transaction. This seam retains the auxiliary's ordinary current
        Goal, native lease, deadline, kind and revision fences, and never
        finalizes or changes the original send job.
        """
        if (run.job_kind != "mail_reply_observation_v1"
            or run.capability_version != "mail-exact-reply-v1" or run.status != "running"
            or observation.get("outcome") not in {"verified_sent_observation", "unknown_observation"}
            or observation.get("no_learning") is not True
            or observation.get("auxiliary_job_id") != run.run_identity):
            raise DurableJobTransitionError("exact Mail observation binding is required")
        self._assert_lease(run, owner=owner, fencing_token=fencing_token)
        if _deadline_expired(run):
            raise DurableJobTransitionError("job deadline has expired")
        await _assert_canonical_goal_fence(db, goal_id=run.goal_id,
            goal_revision=run.goal_revision, owner_kind=run.owner_kind,
            owner_principal_id=run.owner_principal_id, session_id=run.session_id,
            authority=run.declared_authority_json)
        # This readonly kind cannot carry caller-seeded evidence obligations.
        # Inspect canonical dependencies without filesystem work in the writer.
        if _json_load(run.dependencies_json, []) or _job_has_unsafe_effects(
            _effect_ledger_or_raise(run.effect_receipts_json)):
            raise DurableJobTransitionError("Mail observation retains unresolved dependencies or effects")
        checkpoint = _json_load(run.checkpoint_context_json, {})
        private_ref = observation.get("private_artifact")
        if (not isinstance(private_ref, dict) or set(private_ref) != {"path", "digest"}
            or checkpoint.get("private_artifacts", {}).get("observation") != private_ref):
            raise DurableJobTransitionError("Mail observation artifact reservation changed")
        # Physical encryption/publish/readback and actual awaited transport
        # completion were staged by the fixed Mail worker before this writer.
        checkpoint.update(outcome=observation["outcome"], transport_quiescent=True)
        artifacts = [{"artifact_type": "mail_exact_reply", "file_path": private_ref["path"],
            "content_sha256": private_ref["digest"], "exists": True, "no_learning": True}]
        now = _utc_now()
        conditions = [col(WorkflowRunState.id) == run.id,
            col(WorkflowRunState.revision) == _revision(run), col(WorkflowRunState.status) == "running",
            col(WorkflowRunState.lease_owner) == owner, col(WorkflowRunState.lease_expires_at) > now,
            col(WorkflowRunState.fencing_token) == fencing_token]
        _append_goal_fence_condition(conditions, run)
        changed = await db.execute(update(WorkflowRunState).where(*conditions).values(
            status="succeeded", result_digest=_digest(observation),
            artifact_receipts_json=_canonical(artifacts), checkpoint_context_json=_canonical(checkpoint),
            result_summary=observation["outcome"], finished_at=now, updated_at=now,
            heartbeat_at=now, lease_owner=None, lease_expires_at=None,
            revision=WorkflowRunState.revision + 1).execution_options(synchronize_session=False))
        if not _rowcount_is_one(changed):
            raise DurableJobLeaseError("Mail observation changed before atomic completion")

    async def complete_calendar_observation_in_session(
        self, db, run, *, owner: str, fencing_token: int, observation: Mapping[str, Any],
    ) -> None:
        """Compose fixed readonly Calendar recovery with its original-row CAS.

        The Calendar writer validates original provenance and current Root in the
        same transaction. This seam retains the auxiliary's ordinary current
        Goal, native lease, deadline, kind and revision fences, and never
        finalizes or changes the original reschedule job.
        """
        if (run.job_kind != "calendar_reschedule_observation_v1"
            or run.capability_version != "calendar-exact-reschedule-v1" or run.status != "running"
            or observation.get("outcome") not in {"verified_reschedule_observation", "unknown_observation"}
            or observation.get("no_learning") is not True
            or observation.get("auxiliary_job_id") != run.run_identity):
            raise DurableJobTransitionError("exact Calendar observation binding is required")
        self._assert_lease(run, owner=owner, fencing_token=fencing_token)
        if _deadline_expired(run):
            raise DurableJobTransitionError("job deadline has expired")
        await _assert_canonical_goal_fence(db, goal_id=run.goal_id,
            goal_revision=run.goal_revision, owner_kind=run.owner_kind,
            owner_principal_id=run.owner_principal_id, session_id=run.session_id,
            authority=run.declared_authority_json)
        # This readonly kind cannot carry caller-seeded evidence obligations.
        # Inspect canonical dependencies without filesystem work in the writer.
        if _json_load(run.dependencies_json, []) or _job_has_unsafe_effects(
            _effect_ledger_or_raise(run.effect_receipts_json)):
            raise DurableJobTransitionError("Calendar observation retains unresolved dependencies or effects")
        checkpoint = _json_load(run.checkpoint_context_json, {})
        private_ref = observation.get("private_artifact")
        if (not isinstance(private_ref, dict) or set(private_ref) != {"path", "digest"}
            or checkpoint.get("private_artifacts", {}).get("observation") != private_ref):
            raise DurableJobTransitionError("Calendar observation artifact reservation changed")
        # Physical encryption/publish/readback and actual awaited transport
        # completion were staged by the fixed Calendar worker before this writer.
        checkpoint.update(outcome=observation["outcome"], transport_quiescent=True)
        artifacts = [{"artifact_type": "calendar_exact_reschedule", "file_path": private_ref["path"],
            "content_sha256": private_ref["digest"], "exists": True, "no_learning": True}]
        now = _utc_now()
        conditions = [col(WorkflowRunState.id) == run.id,
            col(WorkflowRunState.revision) == _revision(run), col(WorkflowRunState.status) == "running",
            col(WorkflowRunState.lease_owner) == owner, col(WorkflowRunState.lease_expires_at) > now,
            col(WorkflowRunState.fencing_token) == fencing_token]
        _append_goal_fence_condition(conditions, run)
        changed = await db.execute(update(WorkflowRunState).where(*conditions).values(
            status="succeeded", result_digest=_digest(observation),
            artifact_receipts_json=_canonical(artifacts), checkpoint_context_json=_canonical(checkpoint),
            result_summary=observation["outcome"], finished_at=now, updated_at=now,
            heartbeat_at=now, lease_owner=None, lease_expires_at=None,
            revision=WorkflowRunState.revision + 1).execution_options(synchronize_session=False))
        if not _rowcount_is_one(changed):
            raise DurableJobLeaseError("Calendar observation changed before atomic completion")

    async def _assert_routine_publication_admission_guard(
        self,
        db: Any,
        *,
        spec: DurableJobSpec,
        guard: DurableJobRoutinePublicationAdmissionGuard,
        now: datetime,
        dialect_name: str,
    ) -> None:
        """Fence an out-of-tree routine publication before its M3 insert.

        Cancellation settles the routine child and parent in durable state,
        while the GitHub publication remains a separate job for approval
        recovery.  The final M3 admission must therefore lock and validate
        both rows in this transaction; a preflight projection alone leaves a
        cancellation/admission window.
        """

        if spec.identity.job_kind != "github_followthrough_v1":
            raise DurableJobTransitionError(
                "routine publication admission guard has an invalid job kind"
            )
        if spec.identity.owner_kind != "user":
            raise DurableJobTransitionError(
                "routine publication admission guard requires a user job"
            )
        if (
            spec.identity.owner_principal_id != guard.owner_principal_id
            or _text(spec.session_id) != guard.owner_session_id
            or _text(spec.operator_session_id or spec.session_id) != guard.owner_session_id
        ):
            raise DurableJobLeaseError("routine publication admission owner binding is stale")

        parent_id = guard.routine_parent_job_id
        child_id = guard.publication_child_job_id
        if parent_id == child_id or parent_id == spec.identity.job_id or child_id == spec.identity.job_id:
            raise DurableJobTransitionError(
                "routine publication admission identities are invalid"
            )

        statement = select(WorkflowRunState).where(
            col(WorkflowRunState.run_identity).in_((parent_id, child_id))
        )
        if dialect_name != "sqlite":
            # The SQLite path is protected by BEGIN IMMEDIATE in admit_job;
            # row locks provide the equivalent serialization on a server DB.
            statement = statement.with_for_update()
        rows = (await db.execute(statement)).scalars().all()
        by_identity = {_text(row.run_identity): row for row in rows}
        parent = by_identity.get(parent_id)
        child = by_identity.get(child_id)
        if parent is None or child is None:
            raise DurableJobLeaseError(
                "routine publication admission parent or child is missing"
            )

        def _live_lease(run: WorkflowRunState) -> bool:
            try:
                expiry = _as_utc(run.lease_expires_at)
            except ValueError as exc:
                raise DurableJobLeaseError(
                    "routine publication admission lease metadata is malformed"
                ) from exc
            return bool(_text(run.lease_owner)) and expiry is not None and expiry > now

        if (
            parent.job_kind != "routine_invocation"
            or parent.owner_kind != "user"
            or _text(parent.owner_principal_id) != guard.owner_principal_id
            or _text(parent.session_id) != guard.owner_session_id
            or _text(parent.operator_session_id or parent.session_id) != guard.owner_session_id
            or parent.status != "running"
            or not _live_lease(parent)
            or int(parent.fencing_token or 0) != guard.routine_parent_fencing_token
        ):
            raise DurableJobLeaseError(
                "routine publication admission parent fence is stale or expired"
            )

        if (
            child.job_kind != "routine_github_followthrough_child"
            or child.owner_kind != "user"
            or _text(child.owner_principal_id) != guard.owner_principal_id
            or _text(child.session_id) != guard.owner_session_id
            or _text(child.operator_session_id or child.session_id) != guard.owner_session_id
            or _text(child.parent_job_id) != parent_id
            or int(child.parent_fencing_token or 0)
            != guard.publication_child_parent_fencing_token
            or int(child.fencing_token or 0) != guard.publication_child_fencing_token
            or guard.publication_child_parent_fencing_token
            != guard.routine_parent_fencing_token
            or _text(child.goal_id) != _text(parent.goal_id)
            or child.goal_revision != parent.goal_revision
        ):
            raise DurableJobLeaseError(
                "routine publication admission child binding is stale"
            )

        child_status = _text(child.status)
        if child_status == "running":
            if not _live_lease(child) or int(child.fencing_token or 0) <= 0:
                raise DurableJobLeaseError(
                    "routine publication admission child lease is stale or expired"
                )
        elif child_status == "blocked":
            # This is the canonical approval-held representation after M4
            # settles its wrapper child.  A blocked child with any lease is
            # ambiguous and cannot admit a new out-of-tree publication.
            if child.lease_owner is not None or child.lease_expires_at is not None:
                raise DurableJobLeaseError(
                    "routine publication admission child blocked lease is invalid"
                )
        else:
            raise DurableJobTransitionError(
                "routine publication admission child is not current"
            )

        parent_authority = _json_load(parent.declared_authority_json, {})
        child_authority = _json_load(child.declared_authority_json, {})
        m3_authority = spec.declared_authority
        m3_inputs = spec.inputs
        if not all(
            isinstance(value, Mapping)
            for value in (parent_authority, child_authority, m3_authority, m3_inputs)
        ):
            raise DurableJobTransitionError(
                "routine publication admission authority is malformed"
            )

        authority_binding = _safe_routine_publication_binding(
            m3_authority.get("routine_binding")
        )
        input_binding = _safe_routine_publication_binding(
            m3_inputs.get("routine_binding")
        )
        if authority_binding is None or input_binding is None or authority_binding != input_binding:
            raise DurableJobTransitionError(
                "routine publication admission binding is malformed"
            )
        binding = authority_binding
        routine_statement = select(GuardianRoutine).where(
            col(GuardianRoutine.id) == binding["routine_id"],
            col(GuardianRoutine.owner_principal_id) == guard.owner_principal_id,
            col(GuardianRoutine.owner_session_id) == guard.owner_session_id,
        )
        version_statement = select(GuardianRoutineVersion).where(
            col(GuardianRoutineVersion.routine_id) == binding["routine_id"],
            col(GuardianRoutineVersion.version) == binding["routine_version"],
        )
        if dialect_name != "sqlite":
            # The SQLite path is already inside BEGIN IMMEDIATE.  A row lock
            # on both canonical lifecycle records provides the same admission
            # serialization on a server database.
            routine_statement = routine_statement.with_for_update()
            version_statement = version_statement.with_for_update()
        routine = (await db.execute(routine_statement)).scalars().first()
        version = (await db.execute(version_statement)).scalars().first()
        if routine is None or version is None:
            raise DurableJobLeaseError(
                "routine publication admission canonical routine is missing"
            )
        if (
            _text(routine.state) != "active"
            or int(routine.revision or 0) != binding["routine_revision"]
            or int(routine.current_version or 0) != binding["routine_version"]
            or _text(version.installed_package_digest) != binding["package_digest"]
        ):
            raise DurableJobLeaseError(
                "routine publication admission canonical routine is stale or inactive"
            )
        if (
            binding["parent_invocation_job_id"] != parent_id
            or binding["publication_child_job_id"] != child_id
            or binding["owner_principal_id"] != guard.owner_principal_id
            or binding["owner_session_id"] != guard.owner_session_id
            or binding["goal_id"] != _text(parent.goal_id)
            or binding["goal_revision"] != parent.goal_revision
            or _text(spec.goal_id) != _text(parent.goal_id)
            or spec.goal_revision != parent.goal_revision
        ):
            raise DurableJobLeaseError(
                "routine publication admission binding is stale"
            )

        parent_fields = (
            ("routine_id", "routine_id"),
            ("routine_revision", "routine_revision"),
            ("routine_version", "routine_version"),
            ("package_digest", "package_digest"),
            ("invocation_uuid", "invocation_uuid"),
            ("source_watch_id", "source_watch_id"),
            ("connection_id", "github_connection_id"),
            ("connection_revision", "github_connection_revision"),
            ("repository", "github_repository"),
            ("action", "github_action"),
        )
        child_fields = parent_fields
        if any(parent_authority.get(auth_key) != binding[binding_key] for binding_key, auth_key in parent_fields):
            raise DurableJobLeaseError(
                "routine publication admission parent authority is stale"
            )
        if any(child_authority.get(auth_key) != binding[binding_key] for binding_key, auth_key in child_fields):
            raise DurableJobLeaseError(
                "routine publication admission child authority is stale"
            )
        if (
            _text(child_authority.get("parent_job_id")) != parent_id
            or int(child_authority.get("parent_fencing_token") or 0)
            != guard.routine_parent_fencing_token
            or _text(child_authority.get("routine_invocation_job_id")) != parent_id
            or _text(child_authority.get("step_id")) != "github_followthrough"
            or _text(child_authority.get("m3_job_id")) != spec.identity.job_id
            or _text(child_authority.get("publication_operation_uuid"))
            != binding["operation_uuid"]
        ):
            raise DurableJobLeaseError(
                "routine publication admission child authority is stale"
            )

        # The child checkpoint is the durable identity written before the
        # external prepare call.  It prevents a caller from borrowing a
        # different routine child merely by presenting a matching JSON
        # binding.  Both the pre-admission and approval-held forms are valid;
        # cancellation uses a terminal child status and is rejected above.
        checkpoints = _json_load(child.checkpoint_receipts_json, [])
        if not isinstance(checkpoints, list):
            raise DurableJobTransitionError(
                "routine publication admission child checkpoints are malformed"
            )
        checkpoint = next(
            (
                item
                for item in reversed(checkpoints)
                if isinstance(item, Mapping)
                and item.get("checkpoint_id")
                in {"routine-child:adoption_pending", "routine-child:prepared"}
            ),
            None,
        )
        payload = checkpoint.get("payload") if isinstance(checkpoint, Mapping) else None
        if not isinstance(payload, Mapping) or _text(payload.get("m3_job_id")) != spec.identity.job_id:
            raise DurableJobTransitionError(
                "routine publication admission child checkpoint is stale"
            )

    async def admit_job(
        self, spec: DurableJobSpec, *, repo_node_posture_expectation: dict[str, Any] | None = None,
        selected_context_admission=None,
        admission_authority_check: Callable[[Any, Any], Awaitable[None]] | None = None,
        opportunity_preference_witness=None,
        near_text_policy_scope=None,
        native_research_projection=None,
    ) -> dict[str, Any]:
        # Internal server-only copy of actual selected Node preflight facts.
        # A separate method argument cannot be supplied by spec/request
        # serialization and is never persisted as durable authority itself.
        identity = spec.identity
        if identity.job_kind == "audio_transcription_v1":
            # #1179 retired voice input; historical runs of this kind stay
            # readable, but no new audio transcription can be admitted.
            raise DurableJobAdmissionDenied("audio_route_retired")
        if identity.job_kind == "general_task_native_tool_v1":
            from src.workflows.general_task_guard import is_fixed_child_admission
            if not is_fixed_child_admission(admission_authority_check):
                raise DurableJobAdmissionDenied("general_task_fixed_native_admission_required")
        if near_text_policy_scope is not None:
            from src.work_board.near_text_native import validate_native_policy_scope
            validate_native_policy_scope(near_text_policy_scope, run_or_identity=identity, phase="admit")
        if identity.job_kind == "selected_context_v1":
            from src.workflows.selected_context_runtime import AdmissionProof
            if not isinstance(selected_context_admission, AdmissionProof) or not spec.source_task_id:
                raise DurableJobAdmissionDenied("selected_context_proof_required")
        elif selected_context_admission is not None or spec.source_task_id is not None:
            raise DurableJobAdmissionDenied("selected_context_proof_unexpected")
        if not spec.declared_authority:
            raise ValueError("declared_authority is required before admission")
        _validate_admission_authority(spec)
        if not 0 <= int(spec.priority) <= 100:
            raise ValueError("priority must be between 0 and 100")
        if int(spec.max_attempts) < 1:
            raise ValueError("max_attempts must be at least 1")
        if spec.max_outstanding_jobs is not None:
            if isinstance(spec.max_outstanding_jobs, bool) or not 1 <= int(spec.max_outstanding_jobs) <= 16:
                raise ValueError("max_outstanding_jobs must be between 1 and 16")
        if identity.job_id in _string_list(spec.dependencies):
            raise DurableJobTransitionError("a durable job cannot depend on itself")
        deadline = _as_utc(spec.deadline_at)
        now = _utc_now()
        input_digest, safe_inputs = _safe_durable_inputs(spec.inputs, discovery=identity.job_kind == "goal_public_discovery_v1")
        run_fingerprint = _bounded_identifier(
            spec.run_fingerprint or input_digest,
            field_name="run_fingerprint",
        )
        authority_budget = _authority_budget_microusd(spec.declared_authority)
        if spec.budget_microusd is not None and authority_budget is not None:
            if int(spec.budget_microusd) != authority_budget:
                raise DurableJobIdempotencyConflict(
                    "budget_microusd conflicts with declared authority"
                )
        budget_microusd = (
            spec.budget_microusd
            if spec.budget_microusd is not None
            else authority_budget
        )
        if budget_microusd is not None:
            if isinstance(budget_microusd, bool) or int(budget_microusd) < 0:
                raise ValueError("budget_microusd must be a nonnegative integer")
            budget_microusd = int(budget_microusd)
        budget_digest = _text(
            spec.budget_digest,
            _digest({"budget_microusd": budget_microusd}),
        )
        if budget_digest != _digest({"budget_microusd": budget_microusd}):
            raise DurableJobIdempotencyConflict("budget_digest does not match the durable budget")
        binding = _binding(
            owner_principal_id=identity.owner_principal_id,
            goal_id=spec.goal_id,
            goal_revision=spec.goal_revision,
            idempotency_scope=identity.idempotency_scope,
            dedupe_key=identity.idempotency_key,
        )
        authority_digest = _digest(spec.declared_authority)
        from src.work_board.research_contracts import PARENT_KIND as research_parent_kind
        if identity.job_kind == research_parent_kind:
            if native_research_projection is None:
                raise DurableJobAdmissionDenied("research_original_projection_required")
        elif native_research_projection is not None:
            raise DurableJobAdmissionDenied("research_original_projection_unexpected")
        safe_authority = _safe_durable_authority(
            spec.declared_authority,
            native_research_projection=native_research_projection, native_job_kind=identity.job_kind,
            repo_node_posture_expectation=repo_node_posture_expectation,
        )
        root_run_identity = identity.job_id
        branch_depth = 0
        native_procedure_leaf = False
        canonical_goal: Goal | None = None
        async with self._session() as db:
            bind = db.get_bind()
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
            from src.memory.evidence_dependencies import stage_run_dependencies, recheck_run_dependencies
            from src.work_board.repository import BoardError
            admission_dependencies = None
            # Existing immutable admission replay does not authorize new use.
            # Stage physical evidence only for a genuinely new invocation and
            # finish those reads before acquiring the canonical writer.
            prior_admission = await db.scalar(select(WorkflowRunState).where(
                col(WorkflowRunState.idempotency_binding) == binding))
            if prior_admission is None:
                candidate = WorkflowRunState(run_identity=identity.job_id,
                    job_kind=identity.job_kind, owner_principal_id=identity.owner_principal_id,
                    operator_session_id=spec.operator_session_id, goal_id=spec.goal_id,
                    goal_revision=spec.goal_revision, idempotency_key=identity.idempotency_key,
                    declared_authority_json=_canonical(safe_authority))
                try:
                    admission_dependencies = await stage_run_dependencies(db, candidate)
                except (BoardError, OSError, KeyError, TypeError):
                    # The pure canonical guard below commits the stale receipt
                    # for a bound task rather than admitting unreadable input.
                    admission_dependencies = None
            if identity.job_kind == 'general_task_native_tool_v1' and prior_admission is None:
                from src.workflows.general_task_guard import stage_positive_parent
                await stage_positive_parent(self, db, spec.parent_job_id)
            await db.rollback()
            transaction_started = False
            if selected_context_admission is not None:
                # The capture identity is independent from mutable Goal/Root/
                # Task fields. Its exact primary lookup must precede ordinary
                # Goal-derived dedupe, within this same admission transaction.
                if dialect_name == "sqlite":
                    await db.execute(text("BEGIN IMMEDIATE"))
                    transaction_started = True
                from src.workflows.selected_context_runtime import guard_admission
                original = await guard_admission(db, spec, selected_context_admission)
                if original is not None:
                    db.expunge(original)
                    return _deduped_admission(original, binding=original.idempotency_binding)
            if not _text(spec.goal_id) and spec.goal_revision is not None:
                raise DurableJobTransitionError("goal_revision requires a canonical goal")
            if _text(spec.goal_id):
                # The local-first runtime uses SQLite.  Start one immediate
                # write transaction before reading the canonical goal so a
                # goal update/delete cannot race admission. A row-locking
                # backend serializes on the canonical goal row instead.
                if dialect_name == "sqlite" and not transaction_started:
                    await db.execute(text("BEGIN IMMEDIATE"))
                    transaction_started = True
                else:
                    await db.execute(
                        select(Goal.id)
                        .where(col(Goal.id) == spec.goal_id)
                        .with_for_update()
                    )
                canonical_goal = await _assert_canonical_goal_fence(
                    db,
                    goal_id=spec.goal_id,
                    goal_revision=spec.goal_revision,
                    owner_kind=identity.owner_kind,
                    owner_principal_id=identity.owner_principal_id,
                    session_id=spec.session_id,
                    authority=spec.declared_authority,
                )
            if spec.parent_job_id is not None:
                if spec.parent_fencing_token is None:
                    raise DurableJobLeaseError("parent fencing token is required for child admission")
                try:
                    parent_fence = int(spec.parent_fencing_token)
                except (TypeError, ValueError) as exc:
                    raise DurableJobLeaseError("parent job fence is malformed") from exc
                if parent_fence <= 0:
                    raise DurableJobLeaseError("parent job fence is malformed")
                if spec.parent_job_id == identity.job_id:
                    raise DurableJobTransitionError("a durable job cannot parent itself")
                parent = (
                    await db.execute(
                        select(WorkflowRunState).where(
                            col(WorkflowRunState.run_identity) == spec.parent_job_id
                        )
                    )
                ).scalars().first()
                if parent is None:
                    raise DurableJobNotFound(spec.parent_job_id)
                if parent.status != "running":
                    raise DurableJobTransitionError(
                        f"parent job is not running (current={parent.status})"
                    )
                try:
                    parent_expiry = _as_utc(parent.lease_expires_at)
                except ValueError as exc:
                    raise DurableJobLeaseError("parent job lease metadata is malformed") from exc
                if (
                    parent.lease_owner is None
                    or parent_expiry is None
                    or parent_expiry <= now
                    or int(parent.fencing_token or 0) != parent_fence
                ):
                    raise DurableJobLeaseError("parent job fence is stale or expired")
                # A durable child belongs to the same cancellation/readback
                # tree as the validated parent.  The parent fence above is
                # the authority that makes this lineage trustworthy; derive
                # the root only after that validation succeeds.  Legacy rows
                # may have an empty root, so retain their run identity as the
                # safe fallback instead of creating a second tree.
                root_run_identity = _text(getattr(parent, "root_run_identity", None))
                if not root_run_identity:
                    root_run_identity = _text(parent.run_identity)
                try:
                    parent_branch_depth = int(getattr(parent, "branch_depth", 0) or 0)
                except (TypeError, ValueError) as exc:
                    raise DurableJobTransitionError(
                        "parent branch depth is malformed"
                    ) from exc
                if parent_branch_depth < 0:
                    raise DurableJobTransitionError("parent branch depth is malformed")
                branch_depth = parent_branch_depth + 1
                authority_parent = _text(spec.declared_authority.get("routine_parent_job_id"))
                authority_parent_fence = spec.declared_authority.get("routine_parent_fencing_token")
                authority_step = _text(spec.declared_authority.get("routine_step_id"))
                # Native Procedure v2 leaves are real children in the
                # durable tree. Their goal and parent fence must match the
                # already validated parent; callers cannot evade the root
                # outstanding budget by naming an unrelated parent. Legacy
                # parented workflows without this server-owned marker retain
                # their historical admission contract.
                if authority_parent or authority_parent_fence is not None or authority_step:
                    if (
                        _text(spec.goal_id) != _text(parent.goal_id)
                        or spec.goal_revision != parent.goal_revision
                    ):
                        raise DurableJobLeaseError("native leaf goal binding is stale")
                if authority_parent or authority_parent_fence is not None or authority_step:
                    try:
                        # The server-owned native marker is part of the
                        # admission fence.  Do not coerce a bool or string
                        # into a valid fence and accidentally make an
                        # untrusted child eligible for the root exemption.
                        if type(authority_parent_fence) is not int or authority_parent_fence <= 0:
                            raise ValueError
                    except (TypeError, ValueError) as exc:
                        raise DurableJobLeaseError("native leaf parent context is malformed") from exc
                    if (
                        authority_parent != _text(spec.parent_job_id)
                        or authority_parent_fence != parent_fence
                        or not authority_step
                        or parent.job_kind != "guardian_routine_v2"
                        or parent.capability_version != "guardian-routine.v2"
                    ):
                        raise DurableJobLeaseError("native leaf parent context is stale")
                    expected_native_step = {
                        "browser_public_task": "public_browser_check",
                        "calendar_meeting_prep": "selected_meeting_prep",
                        "guardian_source_watch": "source_watch",
                    }.get(_text(identity.job_kind))
                    parent_authority = _json_load(
                        getattr(parent, "declared_authority_json", None), {}
                    )
                    parent_owner_principal = _text(
                        getattr(parent, "owner_principal_id", None)
                        or parent_authority.get("principal")
                    )
                    parent_owner_session = _text(
                        getattr(parent, "operator_session_id", None)
                        or getattr(parent, "session_id", None)
                        or parent_authority.get("session_id")
                    )
                    parent_goal_owner_principal = _text(
                        parent_authority.get("goal_owner_principal_id")
                        or parent_owner_principal
                    )
                    parent_goal_owner_session = _text(
                        parent_authority.get("goal_owner_session_id")
                        or parent_owner_session
                    )
                    native_procedure_leaf = bool(
                        expected_native_step
                        and parent_owner_principal
                        and parent_owner_session
                        and parent_goal_owner_principal
                        and parent_goal_owner_session
                        and authority_step == expected_native_step
                        and _text(spec.declared_authority.get("routine_parent_goal_id"))
                        == _text(parent.goal_id)
                        and type(spec.declared_authority.get("routine_parent_goal_revision")) is int
                        and parent.goal_revision is not None
                        and spec.declared_authority.get("routine_parent_goal_revision")
                        == int(parent.goal_revision)
                        and _text(spec.declared_authority.get("routine_parent_owner_principal_id"))
                        == parent_owner_principal
                        and _text(spec.declared_authority.get("routine_parent_owner_session_id"))
                        == parent_owner_session
                        and _text(spec.declared_authority.get("goal_owner_principal_id"))
                        == parent_goal_owner_principal
                        and _text(spec.declared_authority.get("goal_owner_session_id"))
                        == parent_goal_owner_session
                        and _text(spec.session_id) == _text(parent.session_id)
                        and _text(spec.operator_session_id or spec.session_id)
                        == _text(parent.operator_session_id or parent.session_id)
                        and _text(spec.goal_id) == _text(parent.goal_id)
                        and type(spec.goal_revision) is int
                        and int(spec.goal_revision) == int(parent.goal_revision)
                        and type(spec.parent_fencing_token) is int
                        and type(spec.max_outstanding_jobs) is int
                        and (
                            spec.max_outstanding_jobs
                            == (_canonical_goal_max_outstanding(canonical_goal) or 1)
                        )
                        and _text(parent.job_kind) == "guardian_routine_v2"
                        and _text(parent.capability_version) == "guardian-routine.v2"
                    )
                    if not native_procedure_leaf:
                        raise DurableJobLeaseError("native leaf parent context is incomplete")
            if spec.routine_publication_admission_guard is not None:
                if dialect_name == "sqlite" and not transaction_started:
                    # A guard is meaningful even for a goalless internal row.
                    # Start the same immediate transaction before reading the
                    # parent/child so the final insert cannot follow a stale
                    # cancellation preflight.
                    await db.execute(text("BEGIN IMMEDIATE"))
                    transaction_started = True
                await self._assert_routine_publication_admission_guard(
                    db,
                    spec=spec,
                    guard=spec.routine_publication_admission_guard,
                    now=now,
                    dialect_name=dialect_name,
                )
            if (admission_authority_check is not None or identity.job_kind == "memory.opportunity-preference.v1"
                    or spec.composition_binding is not None) and dialect_name == "sqlite" and not transaction_started:
                await db.execute(text("BEGIN IMMEDIATE"))
                transaction_started = True
            await ensure_sessions_exist(db, [spec.session_id])
            existing = (
                await db.execute(
                    select(WorkflowRunState).where(col(WorkflowRunState.idempotency_binding) == binding)
                )
            ).scalars().first()
            if existing is not None:
                conflicts = _admission_conflicts(
                    existing,
                    spec=spec,
                    input_digest=input_digest,
                    authority_digest=authority_digest,
                    deadline=deadline,
                )
                if conflicts:
                    raise DurableJobIdempotencyConflict(
                        "idempotency binding conflicts on immutable fields: "
                        + ", ".join(conflicts)
                    )
                db.expunge(existing)
                return _deduped_admission(existing, binding=binding)

            native_communication_leaf = False
            if "communication_preparation" in spec.declared_authority:
                from src.work_board.communication_preparation import verify_admission_spec
                native_communication_leaf = await verify_admission_spec(db, admission_authority_check, spec)
            if (
                spec.goal_id is not None
                and spec.max_outstanding_jobs is not None
                and not native_procedure_leaf
                and not native_communication_leaf
            ):
                # This count and the child insert share the same durable
                # transaction.  Unlike the scheduler's advisory listing,
                # this canonical admission fence cannot be bypassed by the
                # list limit or by a second scheduler occurrence.
                outstanding = await db.execute(
                    select(func.count(col(WorkflowRunState.run_identity))).where(
                        col(WorkflowRunState.goal_id) == spec.goal_id,
                        # A workflow step is bounded by its admitted root and
                        # must not consume a second goal-level outstanding
                        # slot. The parent tree still owns child cancellation
                        # and fencing independently.
                        col(WorkflowRunState.parent_job_id).is_(None),
                        col(WorkflowRunState.parent_run_identity).is_(None),
                        # Failed/blocked rows can be explicitly resumed back
                        # to queued, so they remain outstanding until the
                        # run reaches a terminal succeeded/degraded/cancelled
                        # state.
                        col(WorkflowRunState.status).not_in(tuple(DURABLE_JOB_TERMINAL_STATUSES)),
                        col(WorkflowRunState.record_schema_version)
                        >= DURABLE_JOB_RECORD_SCHEMA_VERSION,
                    )
                )
                if int(outstanding.scalar_one() or 0) >= int(spec.max_outstanding_jobs):
                    raise DurableJobAdmissionDenied(
                        "goal_budget_outstanding_limit",
                        goal_id=spec.goal_id,
                    )

            by_id = (
                await db.execute(select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == identity.job_id))
            ).scalars().first()
            if by_id is not None:
                raise DurableJobIdempotencyConflict("job_id already belongs to a different invocation")
            status = "failed" if deadline and deadline <= now else "accepted"
            failure_reason = "deadline_expired" if status == "failed" else None
            run = WorkflowRunState(
                run_identity=identity.job_id,
                root_run_identity=root_run_identity,
                parent_run_identity=spec.parent_job_id,
                parent_job_id=spec.parent_job_id,
                parent_fencing_token=spec.parent_fencing_token,
                workflow_name=identity.job_kind,
                tool_name=identity.job_kind,
                session_id=spec.session_id,
                conversation_id=spec.conversation_id or spec.session_id,
                operator_session_id=spec.operator_session_id,
                status=status,
                branch_depth=branch_depth,
                run_fingerprint=run_fingerprint,
                arguments_json=_canonical(safe_inputs),
                checkpoint_context_json=(_canonical({"schema_version": 1,
                    "metadata": spec.inputs,
                    "pair_file_digest": selected_context_admission.pair.state_file_digest})
                    if selected_context_admission is not None else None),
                approval_context_json=_canonical(safe_authority),
                record_schema_version=DURABLE_JOB_RECORD_SCHEMA_VERSION,
                job_kind=identity.job_kind,
                owner_kind=identity.owner_kind,
                owner_principal_id=identity.owner_principal_id,
                service_id=spec.service_id,
                goal_id=spec.goal_id,
                goal_revision=spec.goal_revision,
                plan_revision=spec.plan_revision,
                candidate_id=spec.candidate_id,
                source_task_id=spec.source_task_id,
                selected_context_reserved_bytes=(spec.inputs["reviewed_byte_count"]
                    if selected_context_admission is not None else None),
                capability_version=identity.capability_version,
                input_digest=input_digest,
                authority_digest=authority_digest,
                budget_digest=budget_digest,
                idempotency_scope=identity.idempotency_scope,
                idempotency_key=identity.idempotency_key,
                idempotency_binding=binding,
                priority=int(spec.priority),
                dependencies_json=_canonical(_string_list(spec.dependencies)),
                resource_claims_json=_canonical(_string_list(spec.resource_claims)),
                declared_authority_json=_canonical(safe_authority),
                deadline_at=deadline,
                max_attempts=int(spec.max_attempts),
                failure_reason=failure_reason,
                checkpoint_receipts_json="[]",
                artifact_receipts_json="[]",
                effect_receipts_json="[]",
            )
            if identity.job_kind == research_parent_kind:
                from src.work_board.research_parent import recheck_native_admission
                admission = await recheck_native_admission(db, run, native_research_projection)
                run.checkpoint_receipts_json = _canonical([{"checkpoint_id": "research:admission",
                    "payload": admission, "state_digest": _digest(admission), "state_keys": sorted(admission),
                    "safe": True, "fencing_token": 0, "recorded_at": now.isoformat()}])
            await recheck_run_dependencies(db, run, admission_dependencies)
            if identity.job_kind in {"forgejo_issue_title_v1", "forgejo_form_transaction_v1", "inference.near-text.v1", "goal_public_discovery_v1"} and admission_authority_check is None:
                raise DurableJobAdmissionDenied("forgejo_fixed_native_admission_required")
            if identity.job_kind == "guardian_opportunity_assess" and admission_authority_check is None:
                raise DurableJobAdmissionDenied("guardian_opportunity_fixed_native_admission_required")
            if identity.job_kind == "memory.opportunity-preference.v1":
                from src.work_board.opportunity_preference_native import recheck_native
                await recheck_native(db,run,witness=opportunity_preference_witness)
            if spec.composition_binding is not None:
                from src.runtime_plugins.ownership import (
                    CompositionBindingError, RuntimeCompositionBinding, validate_invocation)
                if type(spec.composition_binding) is not RuntimeCompositionBinding:
                    raise DurableJobAdmissionDenied("composition_binding_required")
                try:
                    await validate_invocation(db, spec.composition_binding)
                except CompositionBindingError as exc:
                    raise DurableJobAdmissionDenied(exc.reason_code) from exc
                run.composition_binding_json = spec.composition_binding.to_json()
            if admission_authority_check is not None:
                # Server-only capability guard shares the canonical Goal and
                # new-row insert transaction. Exact immutable replay above
                # performs no new authority-bearing admission or callback.
                # #1367: it runs after the read-only composition validation,
                # so it is strictly the last await before the insert; a
                # capability seam's decision is never followed by another await.
                if near_text_policy_scope is not None:
                    if dialect_name != "sqlite" or not transaction_started:
                        raise DurableJobAdmissionDenied("near_policy_writer_required")
                    from src.work_board.near_text_native import enter_native_policy_scope
                    enter_native_policy_scope(near_text_policy_scope, db=db,
                        run_or_identity=identity, phase="admit")
                await admission_authority_check(db, run)
            db.add(run)
            try:
                await db.flush()
            except IntegrityError as exc:
                # The unique binding is the authoritative concurrent-admission
                # fence.  Re-read after rollback so the losing invocation is
                # idempotent when it supplied the same immutable contract, yet
                # still rejects a conflicting job or identity collision.
                await db.rollback()
                if near_text_policy_scope is not None:
                    # The failed insert published no new authority. Release
                    # only after real rollback, before the immutable reread
                    # can open a fresh database transaction.
                    from src.work_board.near_text_native import release_admission_scope_after_rollback
                    release_admission_scope_after_rollback(near_text_policy_scope, db=db)
                existing = (
                    await db.execute(
                        select(WorkflowRunState).where(
                            col(WorkflowRunState.idempotency_binding) == binding
                        )
                    )
                ).scalars().first()
                if existing is not None:
                    conflicts = _admission_conflicts(
                        existing,
                        spec=spec,
                        input_digest=input_digest,
                        authority_digest=authority_digest,
                        deadline=deadline,
                    )
                    if conflicts:
                        raise DurableJobIdempotencyConflict(
                            "idempotency binding conflicts on immutable fields: "
                            + ", ".join(conflicts)
                        ) from exc
                    db.expunge(existing)
                    return _deduped_admission(existing, binding=binding)
                by_id = (
                    await db.execute(
                        select(WorkflowRunState).where(
                            col(WorkflowRunState.run_identity) == identity.job_id
                        )
                    )
                ).scalars().first()
                if by_id is not None:
                    raise DurableJobIdempotencyConflict(
                        "job_id already belongs to a different invocation"
                    ) from exc
                raise DurableJobIdempotencyConflict(
                    "concurrent admission failed before a durable row was visible"
                ) from exc
            db.expunge(run)
            receipt = {
                "kind": "job_admission",
                "status": status,
                "job_id": identity.job_id,
                "idempotency_binding": binding,
                "reason": failure_reason,
                "operator_visible": True,
            }
            return _serialize(run, receipt=receipt)

    async def create_job(self, spec: DurableJobSpec) -> dict[str, Any]:
        """Compatibility alias emphasizing that ScheduledJob is only a trigger."""
        return await self.admit_job(spec)

    async def check_confirmed_audio_task_source(self, db, *, owner, request_id,
                                               message_id, confirmed_digest):
        from src.workflows.audio_native import guard_audio_pair, utc
        from src.db.models import AudioIngressJob, AudioConsentGrant, Message, OperatorSession
        audio = (await db.execute(select(AudioIngressJob).where(
            col(AudioIngressJob.request_id) == request_id).execution_options(populate_existing=True))).scalars().one_or_none()
        if audio is None or not audio.workflow_job_id:
            raise DurableJobLeaseError("audio_confirmed_native_source_required")
        run = await self._fetch(db, audio.workflow_job_id)
        native, audio = await guard_audio_pair(db, run, require_current=False)
        root = await db.get(OperatorSession, native.original_root_id, populate_existing=True)
        now = _utc_now()
        if (owner.principal_id != native.owner_principal_id or owner.session_id != native.original_root_id
            or root is None or root.principal_id != owner.principal_id or root.revoked_at is not None
            or root.is_bearer_tombstone or root.replaced_by_id
            or utc(root.idle_expires_at) <= now or utc(root.absolute_expires_at) <= now
            or run.status != "succeeded" or audio.status != "confirmed"
            or audio.message_id != message_id or audio.confirmed_transcript_digest != confirmed_digest):
            raise DurableJobLeaseError("audio_confirmed_source_changed")
        for reference, boundary in ((native.capture_grant_ref, "capture"), (native.model_grant_ref, "cloud_upload")):
            grant = (await db.execute(select(AudioConsentGrant).where(col(AudioConsentGrant.reference) == reference))).scalars().one_or_none()
            if (grant is None or grant.owner_principal_id != owner.principal_id or grant.operator_session_id != owner.session_id
                or grant.state != "active" or grant.revoked_at is not None or grant.boundary != boundary or utc(grant.expires_at) <= now):
                raise DurableJobLeaseError("audio_confirmed_source_grant_revoked")
        message = await db.get(Message, message_id, populate_existing=True)
        if (message is None or message.session_id != native.conversation_session_id or message.role != "user"
            or hashlib.sha256(message.content.encode()).hexdigest() != confirmed_digest):
            raise DurableJobLeaseError("audio_confirmed_source_changed")
        return audio, message

    async def replace_general_task_manifest(self, job_id, **bindings):
        from src.workflows.general_task_guard import replace_manifest
        return await replace_manifest(self, job_id, **bindings)

    async def admit_general_task_tool_child(self, spec, **bindings):
        from src.workflows.general_task_guard import admit_child
        return await admit_child(self, spec, **bindings)

    async def publish_general_task_step_receipt(self, parent_id, *, staged_artifact,
        child_id, owner, fencing_token, expected_parent_revision,
        repository_final_witness=None, repository_final_authority_check=None,
        repository_final_authority_scope=None, _repository_completion_witness=None):
        from src.workflows.general_task_guard import publish_step_receipt
        return await publish_step_receipt(self, parent_id, staged_artifact=staged_artifact,
            child_id=child_id, owner=owner, fencing_token=fencing_token,
            expected_parent_revision=expected_parent_revision,
            repository_final_witness=repository_final_witness,
            repository_final_authority_check=repository_final_authority_check,
            repository_final_authority_scope=repository_final_authority_scope,
            _repository_completion_witness=_repository_completion_witness)

    async def publish_repository_child_wait(self, child_id, *, owner, fencing_token,
        expected_parent_revision, producer_witness):
        from src.workflows.general_task_guard import publish_repository_child_wait
        return await publish_repository_child_wait(self, child_id, owner=owner,
            fencing_token=fencing_token, expected_parent_revision=expected_parent_revision,
            producer_witness=producer_witness)

    async def resume_repository_child_wait(self, child_id, *, owner,
        expected_parent_revision, expected_child_revision, producer_witness):
        from src.workflows.general_task_guard import resume_repository_child_wait
        return await resume_repository_child_wait(self, child_id, owner=owner,
            expected_parent_revision=expected_parent_revision,
            expected_child_revision=expected_child_revision,
            producer_witness=producer_witness)

    async def publish_general_task_tool_closure(self, child_id, **bindings):
        from src.workflows.general_task_guard import publish_tool_closure
        return await publish_tool_closure(self, child_id, **bindings)

    async def wait_general_task_native_approval(self, child_id, **bindings):
        from src.workflows.general_task_guard import wait_native_approval
        return await wait_native_approval(self, child_id, **bindings)

    async def resume_general_task_native_approval(self, child_id, **bindings):
        from src.workflows.general_task_guard import resume_native_approval
        return await resume_native_approval(self, child_id, **bindings)

    async def cancel_general_task_native_parent(self, parent_id, **bindings):
        from src.workflows.general_task_guard import cancel_native_parent
        return await cancel_native_parent(self, parent_id, **bindings)

    async def observe_general_task_native_cancel_closure(self, child_id, **bindings):
        from src.workflows.general_task_guard import observe_native_cancel_closure
        return await observe_native_cancel_closure(self, child_id, **bindings)

    async def pause_general_task_native_parent(self, parent_id, **bindings):
        from src.workflows.general_task_guard import pause_parent
        return await pause_parent(self, parent_id, **bindings)

    async def resume_general_task_native_parent(self, parent_id, **bindings):
        from src.workflows.general_task_guard import resume_parent
        return await resume_parent(self, parent_id, **bindings)

    async def revise_general_task_operator_paused_parent(self, parent_id, **bindings):
        from src.workflows.general_task_guard import revise_operator_paused_parent
        return await revise_operator_paused_parent(self, parent_id, **bindings)

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        async with self._session() as db:
            run = (
                await db.execute(select(WorkflowRunState).where(col(WorkflowRunState.run_identity) == job_id))
            ).scalars().first()
            if run is None:
                return None
            db.expunge(run)
            return _serialize(run)

    async def get_jobs(self, job_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Read a bounded set of typed jobs in one readonly session."""

        bounded_ids = list(dict.fromkeys(str(item).strip() for item in job_ids if str(item).strip()))[:100]
        if not bounded_ids:
            return {}
        async with self._session() as db:
            runs = (
                await db.execute(
                    select(WorkflowRunState).where(col(WorkflowRunState.run_identity).in_(bounded_ids))
                )
            ).scalars().all()
            result: dict[str, dict[str, Any]] = {}
            for run in runs:
                db.expunge(run)
                result[str(run.run_identity)] = _serialize(run)
            return result

    async def assert_active_lease(
        self,
        job_id: str,
        *,
        owner: str,
        fencing_token: int,
    ) -> dict[str, Any]:
        """Re-read a running job and reject a stale or expired lease."""
        async with self._session() as db:
            run = await self._fetch(db, job_id)
            if run.status != "running":
                raise DurableJobLeaseError("durable job is not running")
            self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            db.expunge(run)
            return _serialize(run)

    async def get_by_idempotency_binding(
        self,
        *,
        owner_principal_id: str,
        goal_id: str | None,
        goal_revision: int | None,
        idempotency_scope: str,
        idempotency_key: str,
        expected_job_id: str | None = None,
        owner_kind: str | None = None,
        service_id: str | None = None,
        session_id: str | None = None,
        operator_session_id: str | None = None,
        job_kind: str | None = None,
        capability_version: str | None = None,
        input_digest: str | None = None,
        authority_digest: str | None = None,
        run_fingerprint: str | None = None,
    ) -> dict[str, Any] | None:
        """Read the exact durable admission for one immutable binding.

        Restart recovery must look up the binding persisted by admission. A
        reconstructed job id is only an advisory hint and cannot prove that a
        durable run belongs to the board attempt. The binding calculation is
        the same canonical function used by ``admit_job``.
        """

        owner_principal_id = _bounded_identifier(
            owner_principal_id,
            field_name="owner_principal_id",
        )
        idempotency_scope = _bounded_identifier(
            idempotency_scope,
            field_name="idempotency_scope",
        )
        idempotency_key = _bounded_identifier(
            idempotency_key,
            field_name="idempotency_key",
        )
        expected_job_id = _bounded_identifier(expected_job_id, field_name="expected_job_id") or None
        owner_kind = _bounded_identifier(owner_kind, field_name="owner_kind") or None
        service_id = _bounded_identifier(service_id, field_name="service_id") or None
        session_id = _bounded_identifier(session_id, field_name="session_id") or None
        operator_session_id = (
            _bounded_identifier(operator_session_id, field_name="operator_session_id") or None
        )
        job_kind = _bounded_identifier(job_kind, field_name="job_kind") or None
        capability_version = (
            _bounded_identifier(capability_version, field_name="capability_version") or None
        )
        input_digest = _bounded_identifier(input_digest, field_name="input_digest") or None
        authority_digest = _bounded_identifier(authority_digest, field_name="authority_digest") or None
        run_fingerprint = _bounded_identifier(run_fingerprint, field_name="run_fingerprint") or None
        binding = _binding(
            owner_principal_id=owner_principal_id,
            goal_id=goal_id,
            goal_revision=goal_revision,
            idempotency_scope=idempotency_scope,
            dedupe_key=idempotency_key,
        )
        async with self._session() as db:
            run = (
                await db.execute(
                    select(WorkflowRunState).where(
                        col(WorkflowRunState.idempotency_binding) == binding,
                    )
                )
            ).scalars().first()
            if run is None:
                return None
            # The binding includes the immutable fields above, and these
            # explicit checks keep a malformed legacy row from being treated
            # as a recovery match merely because its digest collides.
            if (
                run.idempotency_binding != binding
                or run.owner_principal_id != owner_principal_id
                or run.goal_id != goal_id
                or run.goal_revision != goal_revision
                or run.idempotency_scope != idempotency_scope
                or run.idempotency_key != idempotency_key
                or (expected_job_id is not None and run.run_identity != expected_job_id)
                or (owner_kind is not None and run.owner_kind != owner_kind)
                or (service_id is not None and run.service_id != service_id)
                or (session_id is not None and run.session_id != session_id)
                or (
                    operator_session_id is not None
                    and run.operator_session_id != operator_session_id
                )
                or (job_kind is not None and run.job_kind != job_kind)
                or (
                    capability_version is not None
                    and run.capability_version != capability_version
                )
                or (input_digest is not None and run.input_digest != input_digest)
                or (authority_digest is not None and run.authority_digest != authority_digest)
                or (
                    run_fingerprint is not None
                    and run.run_fingerprint != run_fingerprint
                )
            ):
                raise DurableJobIdempotencyConflict(
                    "durable admission binding conflicts on immutable identity"
                )
            db.expunge(run)
            return _serialize(run)

    async def bind_approval_id(
        self,
        job_id: str,
        approval_id: str,
        *,
        owner: str,
        fencing_token: int,
        expected_revision: int | None = None,
        repo_node_posture_expectation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Bind the durable approval row to a leased job exactly once.

        Approval requests are created after a worker has inspected the local
        workspace, so their database id is not known at initial job admission.
        This narrow CAS fills that one field before the job enters
        ``awaiting_approval``.  It cannot replace an existing binding or be
        called without the current execution lease.
        """
        approval_id = _bounded_identifier(approval_id, field_name="approval_id")
        if not approval_id:
            raise DurableJobTransitionError("approval id is required")
        owner = _text(owner)
        if not owner or fencing_token is None:
            raise DurableJobLeaseError("approval binding requires owner and fencing token")
        async with self._session() as db:
            run = await self._fetch(db, job_id)
            current = _json_load(getattr(run, "declared_authority_json", None), {})
            if not isinstance(current, Mapping):
                raise DurableJobTransitionError("durable authority metadata is malformed")
            if current.get("sandbox_profile") == "repo-node24-npm-v1":
                # Check the original complete outer authority before adding
                # an approval id; a recomputed inner hash cannot repair drift.
                if _digest(current) != run.authority_digest:
                    raise DurableJobIdempotencyConflict("Node durable authority digest changed")
                _safe_durable_authority(current, repo_node_posture_expectation=repo_node_posture_expectation)
            existing_id = _authority_approval_id(current)
            if existing_id:
                if existing_id == approval_id:
                    db.expunge(run)
                    return _serialize(
                        run,
                        receipt={
                            "kind": "approval_binding",
                            "status": "deduped",
                            "approval_id": approval_id,
                            "revision": _revision(run),
                            "operator_visible": True,
                        },
                    )
                raise DurableJobIdempotencyConflict(
                    "durable job already has a different approval binding"
                )
            if str(run.status) != "running":
                raise DurableJobTransitionError(
                    f"approval binding requires a running job (current={run.status})"
                )
            current_revision = _revision(run)
            if expected_revision is not None and int(expected_revision) != current_revision:
                raise DurableJobLeaseError("durable job revision is stale")
            now = _utc_now()
            self._assert_lease(run, owner=owner, fencing_token=fencing_token)
            bound_authority = dict(current)
            bound_authority["approval_id"] = approval_id
            safe_bound_authority = _safe_durable_authority(
                bound_authority, repo_node_posture_expectation=repo_node_posture_expectation,
            )
            conditions = [
                col(WorkflowRunState.run_identity) == job_id,
                col(WorkflowRunState.status) == "running",
                col(WorkflowRunState.revision) == current_revision,
                col(WorkflowRunState.lease_owner) == owner,
                col(WorkflowRunState.fencing_token) == fencing_token,
                col(WorkflowRunState.lease_expires_at) > now,
            ]
            await _verify_native_child_sql_scope(db, run)
            _append_parent_fence_condition(conditions, run, now=now)
            updated = await db.execute(
                update(WorkflowRunState)
                .execution_options(synchronize_session=False)
                .where(*conditions)
                .values(
                    declared_authority_json=_canonical(safe_bound_authority),
                    approval_context_json=_canonical(safe_bound_authority),
                    authority_digest=_digest(bound_authority),
                    updated_at=now,
                    heartbeat_at=now,
                    revision=WorkflowRunState.revision + 1,
                )
            )
            if not _rowcount_is_one(updated):
                raise DurableJobLeaseError("durable job changed before approval binding")
            refreshed = await self._fetch(db, job_id)
            receipt = {
                "kind": "approval_binding",
                "status": "recorded",
                "approval_id": approval_id,
                "authority_digest": refreshed.authority_digest,
                "revision": _revision(refreshed),
                "fencing_token": refreshed.fencing_token,
                "operator_visible": True,
            }
            db.expunge(refreshed)
            return _serialize(refreshed, receipt=receipt)

    async def list_jobs(
        self,
        *,
        limit: int = 20,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List canonical typed jobs for operator projections and recovery.

        The workflows API historically queried ``WorkflowStateRepository``;
        that serializer intentionally owns only legacy step rows.  Keep this
        read path beside the typed writes so schema-v2 receipt ledgers are
        projected without asking the legacy repository to mutate or interpret
        them.
        """
        bounded_limit = max(1, min(int(limit), 100))
        async with self._session() as db:
            stmt = (
                select(WorkflowRunState)
                .where(col(WorkflowRunState.record_schema_version) >= DURABLE_JOB_RECORD_SCHEMA_VERSION)
                .order_by(col(WorkflowRunState.updated_at).desc())
                .limit(bounded_limit)
            )
            if session_id:
                stmt = stmt.where(col(WorkflowRunState.session_id) == session_id)
            runs = (await db.execute(stmt)).scalars().all()
            serialized: list[dict[str, Any]] = []
            for run in runs:
                db.expunge(run)
                serialized.append(_serialize(run))
            return serialized

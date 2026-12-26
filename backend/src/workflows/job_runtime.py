"""Bounded durable invocation contract backed by ``WorkflowRunState``.

The workflow state table is the canonical execution record.  This module adds
the typed admission/lifecycle operations needed by capabilities without
introducing another queue or state machine.  It deliberately records hashes
and structural metadata for inputs, checkpoints, and results; callers must
store sensitive values in their existing governed stores.

Implementation is split across focused submodules (#1520); this facade
composes ``DurableJobRepository`` and re-exports every historical public and
private symbol so all existing imports and test monkeypatches remain intact.
"""

from __future__ import annotations

from src.utils.canonical import as_utc, canonical, digest, utc_now
from src.workflows.inference_accounting import InferenceAccountingRepositoryMixin
from src.workflows.job_runtime_admission import _DurableJobAdmissionMixin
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
    native_physical_cleanup_binding_payload,
)
from src.workflows.job_runtime_effects import _DurableJobEffectsMixin
from src.workflows.job_runtime_execution import _DurableJobExecutionMixin
from src.workflows.job_runtime_helpers import (
    _ROUTINE_PUBLICATION_BINDING_FIELDS,
    _ROUTINE_PUBLICATION_BINDING_REVISIONS,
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
    _resolve_readback_observations,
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
    _serialize,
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
    _verify_native_child_sql_scope,
    durable_lease_id,
    native_external_effect_state,
)
from src.workflows.job_runtime_lifecycle import _DurableJobLifecycleMixin


def get_session():
    """Resolve the shared session factory through the durable-state module.

    Keeping this narrow proxy makes the canonical repository's database
    dependency explicit and patchable in isolated process/database fixtures
    while preserving the runtime migration hook that owns the session factory.
    """
    from src.workflows import durable_state

    return durable_state.get_session()


# The generic canonicalization, digest and UTC helpers moved to the shared
# owner src/utils/canonical.py (#1587).  The historical private names stay
# as aliases so every existing import site keeps working and the digest
# bytes are unchanged; new code imports the owner.
_utc_now = utc_now
_as_utc = as_utc
_canonical = canonical
_digest = digest


class DurableJobRepository(
    _DurableJobAdmissionMixin,
    _DurableJobLifecycleMixin,
    _DurableJobExecutionMixin,
    _DurableJobEffectsMixin,
    InferenceAccountingRepositoryMixin,
):
    """Persistence operations for the one canonical workflow job record."""


durable_job_repository = DurableJobRepository()


__all__ = [
    "DURABLE_JOB_RECORD_SCHEMA_VERSION",
    "DURABLE_JOB_STATUSES",
    "DURABLE_JOB_TRANSITIONS",
    "DURABLE_JOB_TERMINAL_STATUSES",
    "DEPENDENCY_FAILURE_STATUSES",
    "DEPENDENCY_UNRESOLVED_STATUSES",
    "RECONCILIATION_RECEIPT_STATUSES",
    "UNCERTAIN_EXTERNAL_EFFECT_STATUSES",
    "UNRESOLVED_EFFECT_STATUSES",
    "REMOTE_INFERENCE_RECEIPT_STATUSES",
    "REMOTE_INFERENCE_EFFECT_STATUSES",
    "DurableJobError",
    "DurableJobNotFound",
    "DurableJobTransitionError",
    "DurableJobIdempotencyConflict",
    "DurableJobLeaseError",
    "DurableJobIdentity",
    "DurableJobSpec",
    "DurableJobRepository",
    "_canonical_remote_inference_receipt",
    "get_session",
    "durable_job_repository",
]

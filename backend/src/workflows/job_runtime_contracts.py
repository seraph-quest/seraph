"""Contracts, constants, exceptions, and spec dataclasses for durable jobs.

Extracted from ``src/workflows/job_runtime.py`` (#1520).  All public and
private names remain re-exported from ``src.workflows.job_runtime``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.db.models import WorkflowRunState


def _text(value: Any) -> str:
    return str(value or "").strip()


def _jr_module() -> Any:
    from src.workflows import job_runtime

    return job_runtime


def _jr_utc_now() -> datetime:
    return _jr_module()._utc_now()


def _jr_canonical(value: Any) -> str:
    return _jr_module()._canonical(value)


def _jr_serialize(
    run: WorkflowRunState,
    *,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    serialize = _jr_module()._serialize
    if receipt is None:
        return serialize(run)
    return serialize(run, receipt=receipt)


async def _jr_verify_native_child_sql_scope(
    db: Any,
    run: WorkflowRunState,
    *,
    _repository_completion_witness: Any = None,
) -> None:
    verify = _jr_module()._verify_native_child_sql_scope
    if _repository_completion_witness is None:
        await verify(db, run)
        return
    await verify(
        db,
        run,
        _repository_completion_witness=_repository_completion_witness,
    )


def _jr_get_session() -> Any:
    return _jr_module().get_session()


@dataclass(frozen=True)
class NodeProcessCleanupSettlement:
    """Internal original authority request, never a caller-supplied proof."""
    job_id: str
    expected_revision: int
    owner_principal_id: str
    owner_session_id: str
    authority: Mapping[str, Any]
    dispatch: Mapping[str, Any]


@dataclass(frozen=True)
class NativePhysicalCleanupBinding:
    """Internal exact original resource identity; never a browser proof body."""
    job_id: str
    expected_revision: int
    original_owner_principal_id: str
    original_operator_session_id: str
    original_session_id: str
    input_digest: str
    authority_digest: str
    run_fingerprint: str
    attempt_count: int
    lease_owner: str
    fencing_token: int
    resource_claim: str
    witness_digest: str


@dataclass(frozen=True)
class NativePhysicalCleanupProof:
    """Actual resource-owner callback result, not operator-asserted evidence."""
    witness_digest: str
    proof_kind: str
    succeeded_adoption_verified: bool = False


@dataclass(frozen=True)
class ConnectedSourcePhysicalCleanupOwner:
    """Fixed source owner: local proof recheck and same-writer pointer release."""
    verify_cleanup: Callable[..., Awaitable[NativePhysicalCleanupProof]]
    release_pointer: Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class BrowserPhysicalCleanupOwner:
    """Fixed browser owner: nonblocking local lane proof recheck only."""
    verify_cleanup: Callable[..., Awaitable[NativePhysicalCleanupProof]]


def native_physical_cleanup_binding_payload(binding: NativePhysicalCleanupBinding) -> dict[str, Any]:
    return {key: value for key, value in vars(binding).items() if key != "expected_revision"}


DURABLE_JOB_RECORD_SCHEMA_VERSION = 2

# A repair execution reservation is a safety boundary rather than ordinary
# checkpoint history.  It must survive bounded history churn until the exact
# same job/attempt/fence publishes cleanup and readback proof.  Keep the
# latest receipt for each of these ids when trimming any checkpoint history.
_REPO_REPAIR_RESERVATION_CHECKPOINT_IDS = frozenset(
    {
        "repo-repair-execution-reservation",
        "repo-repair-execution-release",
        "native-physical-resource-reservation",
        "native-physical-resource-cleanup",
    }
)


# Higher priority values are selected first by a future broker.  The contract
# itself only persists the value and never starts a second scheduler.
DURABLE_JOB_STATUSES = (
    "accepted",
    "queued",
    "running",
    "awaiting_approval",
    "paused",
    "blocked",
    # Restart recovery keeps uncertain external work in explicit, operator
    # reconciled states. Neither state is retryable until an outcome is known.
    "unknown_external_effect",
    "cost_liability",
    "failed",
    "degraded",
    "succeeded",
    "cancelled",
)

# Job kinds whose in-process owner keys its lease validity to owner + fencing
# token, not to the wall clock (#1309, slice 3): ``renew_fenced_lease`` re-takes
# an expired lease while the job is still ``running`` under the same owner and
# fence. Another claim or boot recovery bumps the fence, which is the real change
# that ends the owner's right to write. Every other job kind keeps its lease rules.
# Slice 4 adds the connector send (``connectors.sender``): no wall-clock gate may
# drop or duplicate a send.
CONNECTOR_READ_JOB_KIND = "connector_read_v1"
CONNECTOR_SEND_JOB_KIND = "connector_send_v1"
FENCED_LEASE_JOB_KINDS = frozenset({CONNECTOR_READ_JOB_KIND, CONNECTOR_SEND_JOB_KIND})

DURABLE_JOB_TRANSITIONS: dict[str, frozenset[str]] = {
    "accepted": frozenset({
        "queued",
        "blocked",
        "unknown_external_effect",
        "cost_liability",
        "failed",
        "cancelled",
    }),
    "queued": frozenset({
        "running",
        "blocked",
        "unknown_external_effect",
        "cost_liability",
        "failed",
        "cancelled",
    }),
    "running": frozenset({
        "awaiting_approval",
        "paused",
        "blocked",
        "unknown_external_effect",
        "cost_liability",
        "failed",
        "degraded",
        "succeeded",
        "cancelled",
    }),
    # The transition is legal only through ``resume_approved_job`` (or an
    # equivalent caller that supplies the current approval binding).  The
    # generic resume operation remains fail-closed below.
    "awaiting_approval": frozenset({"queued", "blocked", "failed", "cancelled"}),
    "paused": frozenset({
        "queued",
        "blocked",
        "unknown_external_effect",
        "cost_liability",
        "failed",
        "cancelled",
    }),
    "blocked": frozenset({
        "queued",
        "unknown_external_effect",
        "cost_liability",
        "failed",
        "cancelled",
    }),
    "unknown_external_effect": frozenset({"blocked", "failed", "cancelled"}),
    "cost_liability": frozenset({"blocked", "failed", "cancelled"}),
    # A failed local execution can be explicitly settled when recovery has
    # proved that no external effect remains. Unknown effect history is
    # redirected to reconciliation below rather than silently cancelled.
    "failed": frozenset({"queued", "cancelled", "unknown_external_effect", "cost_liability"}),
    "degraded": frozenset(),
    "succeeded": frozenset(),
    "cancelled": frozenset(),
}
DURABLE_JOB_TERMINAL_STATUSES = frozenset({"succeeded", "degraded", "cancelled"})
# #1386: an approved mail reply send (``mail_reply_send.SEND_KIND``) or calendar
# reschedule write (``calendar_reschedule.SEND_KIND``) is admitted only by its own
# seam-aware paused -> queued transition (``execute``'s ``queue_authority_check``).
SEAM_ADMITTED_SEND_KINDS = frozenset({"mail_reply_send_v1", "calendar_reschedule_v1"})
UNCERTAIN_EXTERNAL_EFFECT_STATUSES = frozenset({"unknown_external_effect", "cost_liability"})
UNRESOLVED_EFFECT_STATUSES = frozenset({"unknown", "intent", "dispatched"})
DEPENDENCY_FAILURE_STATUSES = frozenset({"failed", "cancelled"})
DEPENDENCY_UNRESOLVED_STATUSES = frozenset({
    "unknown_external_effect",
    "cost_liability",
})
UNSAFE_RETRY_REASONS = frozenset({
    "unknown_external_effect",
    "cost_liability",
    "stale_lease_unknown_external_effect",
    "stale_lease_cost_liability",
})
# These failures may have crossed a remote/effect boundary. An empty or
# corrupt ledger cannot be treated as proof that no effect occurred.
EFFECT_RECONCILIATION_REQUIRED_REASONS = frozenset({
    "dispatch_timeout",
    "provider_timeout",
    "provider_error",
    "remote_timeout",
    "remote_error",
    "unknown_external_effect",
    "cost_liability",
    "stale_lease_unknown_external_effect",
    "stale_lease_cost_liability",
})

# Remote admission remains process-local, but an existing durable job may keep
# an operator-safe projection of its admission lifecycle in the canonical
# effect ledger.  These values describe the broker receipt; they are not a
# second durable job state machine.
REMOTE_INFERENCE_RECEIPT_STATUSES = frozenset(
    {"queued", "running", "blocked", "succeeded", "settled", "failed", "cancelled", "expired", "rejected"}
)
REMOTE_INFERENCE_EFFECT_STATUSES = {
    "queued": "unknown",
    "running": "unknown",
    "blocked": "blocked",
    "succeeded": "succeeded",
    "settled": "succeeded",
    "failed": "failed",
    "cancelled": "failed",
    "expired": "failed",
    "rejected": "failed",
}
# Job kinds whose one governed remote inference call is the job's whole
# external effect (#1302). Only these may be closed as ``succeeded`` by stale
# recovery from a settled broker receipt. A job that makes several calls can
# crash between calls, and its first settled receipt proves nothing about the
# rest. Goal discovery is left running by this sweep (it cannot pass the
# programme writer fence) and held by its programme owner; native repository
# repair roots (v3/v4) are protected lineage and skipped. Any other kind, such
# as a historical ordinary (v1/v2) repository root, is left ``blocked``
# (``stale_lease_requires_reconciliation``) for the operator to reconcile,
# then retry or cancel; nothing resumes it automatically. Recovery never
# re-sends a contacted request either way.
SINGLE_REMOTE_CALL_JOB_KINDS = frozenset({
    "calendar_meeting_prep",
    "guardian_opportunity_assess",
    "inference.near-text.v1",
    "mail_reply_draft",
    "readonly_research_child",
    "runtime_service_governed_v1",
    "strategist_tick",
    "work_board_proposal",
})
RECONCILIATION_RECEIPT_STATUSES = frozenset({"read_back", "settled", "reconciled"})
RECONCILIATION_RECEIPT_FIELDS = (
    "schema_version",
    "effect_id",
    "effect_type",
    "target_path",
    "status",
    "outcome",
    "actual_cost_microusd",
    "readback_digest",
    "target_digest",
    "provider_operation_id",
    "observed_at",
    "operator_id",
    "adapter_idempotency_key",
)
REMOTE_INFERENCE_RECEIPT_FIELDS = (
    "schema_version",
    "operation_id",
    "job_id",
    "owner_id",
    "parent_job_id",
    "runtime_path",
    "priority",
    "priority_rank",
    "status",
    "queue_position",
    "active_operation_id",
    "fencing_token",
    "reason_code",
    "queued",
    "max_queued",
    "serial_gpu",
    "resource_class",
    "serial_remote_inference",
    "cancel_requested",
    "reconciliation_required",
    "recovery_action",
    "deadline_exceeded",
    "callback_completed",
    "capability_version",
    "owner_outstanding",
    "max_owner_outstanding",
    "cost_reserved_microusd",
    "owner_cost_budget_microusd",
    "unknown_cost_outstanding",
    "cost_settled_microusd",
    "operator_visible",
)


class DurableJobError(RuntimeError):
    """Base error for rejected durable job operations."""


class DurableJobNotFound(DurableJobError):
    pass


class DurableJobTransitionError(DurableJobError, ValueError):
    pass


class DurableJobIdempotencyConflict(DurableJobError, ValueError):
    pass


class DurableJobAdmissionDenied(DurableJobError, ValueError):
    """Raised when a persisted bounded admission budget is exhausted."""

    def __init__(self, reason: str, *, goal_id: str | None = None) -> None:
        self.reason = str(reason)
        self.goal_id = goal_id
        super().__init__(self.reason)


class DurableJobLeaseError(DurableJobError):
    pass


@dataclass(frozen=True, slots=True)
class DurableJobIdentity:
    """Stable identity fields used for idempotent admission."""

    job_id: str
    owner_kind: str
    owner_principal_id: str
    job_kind: str
    capability_version: str
    idempotency_scope: str
    idempotency_key: str

    def __post_init__(self) -> None:
        for field_name in (
            "job_id",
            "owner_kind",
            "owner_principal_id",
            "job_kind",
            "capability_version",
            "idempotency_scope",
            "idempotency_key",
        ):
            if not str(getattr(self, field_name)).strip():
                raise ValueError(f"{field_name} is required")
        if self.owner_kind not in {"user", "service"}:
            raise ValueError("owner_kind must be user or service")


@dataclass(frozen=True, slots=True)
class DurableJobRoutinePublicationAdmissionGuard:
    """Internal CAS binding for a routine-owned GitHub publication job.

    The publication (M3) intentionally remains outside the routine
    invocation job tree so an approval can survive a parent fence rollover.
    Its admission nevertheless has to be serialized with cancellation of the
    routine parent and wrapper child.  These fields are the exact durable
    identities and fences that the admission transaction rechecks.
    """

    routine_parent_job_id: str
    routine_parent_fencing_token: int
    publication_child_job_id: str
    publication_child_fencing_token: int
    publication_child_parent_fencing_token: int
    owner_principal_id: str
    owner_session_id: str

    def __post_init__(self) -> None:
        for field_name in (
            "routine_parent_job_id",
            "publication_child_job_id",
            "owner_principal_id",
            "owner_session_id",
        ):
            if not _text(getattr(self, field_name)):
                raise ValueError(f"{field_name} is required")
        for field_name in (
            "routine_parent_fencing_token",
            "publication_child_fencing_token",
            "publication_child_parent_fencing_token",
        ):
            value = getattr(self, field_name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{field_name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class DurableJobSpec:
    identity: DurableJobIdentity
    inputs: Any = field(default_factory=dict)
    session_id: str | None = None
    conversation_id: str | None = None
    operator_session_id: str | None = None
    parent_job_id: str | None = None
    parent_fencing_token: int | None = None
    goal_id: str | None = None
    goal_revision: int | None = None
    plan_revision: int | None = None
    candidate_id: str | None = None
    source_task_id: str | None = None
    priority: int = 50
    dependencies: tuple[str, ...] = ()
    resource_claims: tuple[str, ...] = ()
    declared_authority: dict[str, Any] = field(default_factory=dict)
    deadline_at: datetime | str | None = None
    max_attempts: int = 1
    max_outstanding_jobs: int | None = None
    service_id: str | None = None
    # ``run_fingerprint`` is the caller's complete immutable execution
    # contract fingerprint.  Older callers omit it and retain the input
    # digest fallback; canonical workflow admission always supplies it.
    run_fingerprint: str | None = None
    budget_microusd: int | None = None
    budget_digest: str | None = None
    # M3 routine publications are admitted outside the durable parent tree so
    # reviewed approvals can be adopted after a parent fence rollover.  When
    # supplied, the repository validates this binding in the same transaction
    # that inserts the M3 row.  Standalone M3 jobs leave it unset.
    routine_publication_admission_guard: DurableJobRoutinePublicationAdmissionGuard | None = None
    # Server-derived Cordis composition vector (RuntimeCompositionBinding).
    # Rechecked in the insert transaction and persisted immutably; every
    # later lease/effect CAS repeats it through ``_append_parent_fence_condition``.
    composition_binding: Any = None


if TYPE_CHECKING:
    class _DurableJobHost:
        def _session(self) -> Any: ...
        async def _fetch(self, db: Any, job_id: str, *, allow_closed: bool = False) -> WorkflowRunState: ...
        def _assert_lease(self, run: WorkflowRunState, *, owner: str | None, fencing_token: int | None) -> None: ...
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
            opportunity_preference_witness: Any = None,
            native_physical_reservation: Any = None,
            _repository_completion_witness: Any = None,
        ) -> dict[str, Any]: ...
        async def get_job(self, job_id: str) -> dict[str, Any] | None: ...
        async def get_jobs(self, job_ids: Any) -> dict[str, dict[str, Any]]: ...
        async def _assert_routine_publication_admission_guard(
            self,
            db: Any,
            *,
            spec: DurableJobSpec,
            guard: DurableJobRoutinePublicationAdmissionGuard,
            now: datetime,
            dialect_name: str,
        ) -> None: ...
        async def _accounting_resume_claim_allowed(self, db: Any, run: Any) -> bool: ...
        async def recover_inference_accounting(
            self, *, now: datetime | None = None, job_id: str | None = None
        ) -> list[dict[str, object]]: ...
else:
    class _DurableJobHost:
        pass

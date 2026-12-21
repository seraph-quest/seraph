"""One-GPU admission contract for governed model-fabric execution.

The broker owns only admission and the process-local serial execution lease.
Durable workflow state remains the canonical job record when a caller has one;
this module does not create a second durable queue or scheduler.  A caller
must provide stable operation, job, and owner identities.  The model-fabric
execution seam uses the durable job identity from its inference context when
available and the request identity otherwise.
"""

from __future__ import annotations


def _callback_error_uncertain(error: BaseException, uncertain_on_error: bool, request) -> bool:
    # Only the canonical accounting transaction can prove that the provider
    # callback never began. Provider failures retain the usual Unknown fence.
    from src.workflows.inference_accounting import proven_contact_denial_for_request
    return uncertain_on_error and not proven_contact_denial_for_request(error, request)

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
import math
import secrets
import threading
import time
from typing import Any, Generic, TypeVar

from src.utils.clock import get_clock


class GpuPriority(str, Enum):
    """The only priority classes admitted to the Seraph GPU lane."""

    INTERACTIVE_CHAT = "interactive_chat"
    APPROVED_OPERATOR = "approved_operator"
    ACCEPTED_SCHEDULED_GOAL = "accepted_scheduled_goal"
    REPORTS_RESEARCH_MEMORY = "reports_research_memory"
    SCREENSHOT_BACKGROUND = "screenshot_background"

    @property
    def rank(self) -> int:
        return {
            GpuPriority.INTERACTIVE_CHAT: 5,
            GpuPriority.APPROVED_OPERATOR: 4,
            GpuPriority.ACCEPTED_SCHEDULED_GOAL: 3,
            GpuPriority.REPORTS_RESEARCH_MEMORY: 2,
            GpuPriority.SCREENSHOT_BACKGROUND: 1,
        }[self]

    @classmethod
    def coerce(cls, value: "GpuPriority | str") -> "GpuPriority":
        if isinstance(value, cls):
            return value
        normalized = str(value or "").strip().lower().replace("-", "_")
        aliases = {
            "interactive": cls.INTERACTIVE_CHAT,
            "chat": cls.INTERACTIVE_CHAT,
            "onboarding": cls.INTERACTIVE_CHAT,
            "high": cls.ACCEPTED_SCHEDULED_GOAL,
            "normal": cls.REPORTS_RESEARCH_MEMORY,
            "scheduled": cls.ACCEPTED_SCHEDULED_GOAL,
            "scheduled_goal": cls.ACCEPTED_SCHEDULED_GOAL,
            "report": cls.REPORTS_RESEARCH_MEMORY,
            "research": cls.REPORTS_RESEARCH_MEMORY,
            "memory": cls.REPORTS_RESEARCH_MEMORY,
            "screenshot": cls.SCREENSHOT_BACKGROUND,
            "background": cls.SCREENSHOT_BACKGROUND,
        }
        try:
            return cls(normalized)
        except ValueError:
            try:
                return aliases[normalized]
            except KeyError as exc:
                raise ValueError(f"unknown GPU priority class: {value!r}") from exc


GPU_ADMISSION_STATUSES = frozenset(
    {
        "queued",
        "running",
        "blocked",
        "succeeded",
        "failed",
        "cancelled",
        "expired",
        "rejected",
    }
)
GPU_ADMISSION_SCHEMA_VERSION = "seraph.gpu-admission.v1"
GPU_RECONCILIATION_ACTION = "reconcile the provider result before releasing the GPU lease"
GPU_ACTIVE_DEADLINE_REASON = "deadline_expired_active"
GPU_CALLBACK_RUNNING_REASON = "provider_callback_still_running"
GPU_OWNER_CAPACITY_REASON = "owner_capacity_exhausted"
GPU_OWNER_REVOCATION_REASON = "owner_revoked"
GPU_PREEMPTED_BY_INTERACTIVE_REASON = "preempted_by_interactive"
DEFAULT_AGING_INTERVAL_SECONDS = 30.0
DEFAULT_MAX_AGING_BOOST = 3


def _normalize_reason_code(value: object, *, field_name: str) -> str:
    """Keep operator-visible reason codes bounded and free of payload text."""
    normalized = str(value or "").strip()
    if (
        not normalized
        or len(normalized) > 64
        or any(character not in "abcdefghijklmnopqrstuvwxyz0123456789_" for character in normalized)
    ):
        raise ValueError(f"{field_name} must be a bounded reason code")
    return normalized


class GpuAdmissionError(RuntimeError):
    """Base error for bounded GPU admission failures."""

    code = "gpu_admission_failed"

    def __init__(self, message: str, *, receipt: "GpuAdmissionReceipt") -> None:
        super().__init__(message)
        self.receipt = receipt


class GpuAdmissionCapacityError(GpuAdmissionError):
    code = "capacity_exhausted"


class GpuAdmissionOwnerRevokedError(GpuAdmissionError):
    code = GPU_OWNER_REVOCATION_REASON


class GpuAdmissionOwnerCapacityError(GpuAdmissionCapacityError):
    code = GPU_OWNER_CAPACITY_REASON


class GpuAdmissionExpiredError(GpuAdmissionError):
    code = "deadline_expired"


class GpuAdmissionUncertainError(GpuAdmissionExpiredError):
    """A callback completed after its deadline and needs reconciliation."""


class GpuAdmissionCancelledError(GpuAdmissionError):
    code = "cancelled"


class GpuAdmissionLeaseError(GpuAdmissionError):
    code = "stale_owner_or_fencing_token"


class GpuPreemptedError(RuntimeError):
    """Raised cooperatively by local GPU callbacks when interactive chat requests preemption."""

    code = GPU_PREEMPTED_BY_INTERACTIVE_REASON

    def __init__(
        self,
        message: str = "Local GPU operation preempted by interactive chat",
        *,
        reason: str = GPU_PREEMPTED_BY_INTERACTIVE_REASON,
    ) -> None:
        super().__init__(message)
        self.reason = _normalize_reason_code(reason, field_name="reason")
        self.code = self.reason


class GpuAdmissionIdentityError(ValueError):
    code = "identity_conflict"


@dataclass(frozen=True, slots=True)
class GpuAdmissionRequest:
    """Typed metadata needed before any GPU provider callback can run."""

    operation_id: str
    job_id: str
    owner_id: str
    priority: GpuPriority
    deadline_at: float
    parent_job_id: str | None = None
    runtime_path: str = ""
    session_id: str = ""
    capability_version: str = ""
    uncertain_on_error: bool | None = None
    # Immutable payload binding for the durable accounting boundary. Model
    # contents remain outside both the broker and the accounting ledger.
    data_digest: str = ""
    # The authenticated operator root session behind a conversation-scoped
    # principal, captured once at admission; durable result adoption
    # authenticates this immutable value, never ambient runtime state.
    operator_session_id: str = ""

    def __post_init__(self) -> None:
        for field_name in ("operation_id", "job_id", "owner_id"):
            value = str(getattr(self, field_name) or "").strip()
            if not value or len(value) > 256:
                raise ValueError(f"{field_name} is required and must be <= 256 characters")
            object.__setattr__(self, field_name, value)
        if self.parent_job_id is not None:
            parent = str(self.parent_job_id).strip()
            if not parent or len(parent) > 256:
                raise ValueError("parent_job_id must be empty or <= 256 characters")
            object.__setattr__(self, "parent_job_id", parent)
        object.__setattr__(self, "priority", GpuPriority.coerce(self.priority))
        deadline = float(self.deadline_at)
        if not math.isfinite(deadline):
            raise ValueError("deadline_at must be a finite Unix timestamp")
        object.__setattr__(self, "deadline_at", deadline)
        runtime_path = str(self.runtime_path or "").strip()
        if len(runtime_path) > 128:
            raise ValueError("runtime_path must be <= 128 characters")
        object.__setattr__(self, "runtime_path", runtime_path)
        for field_name in ("session_id", "capability_version", "operator_session_id"):
            value = str(getattr(self, field_name) or "").strip()
            if len(value) > 256:
                raise ValueError(f"{field_name} must be <= 256 characters")
            object.__setattr__(self, field_name, value)
        if self.uncertain_on_error is not None:
            object.__setattr__(self, "uncertain_on_error", bool(self.uncertain_on_error))

    @classmethod
    def from_inference_context(
        cls,
        context: Any,
        *,
        operation_id: str | None = None,
        parent_job_id: str | None = None,
        priority: GpuPriority | str | None = None,
        uncertain_on_error: bool | None = None,
    ) -> "GpuAdmissionRequest":
        """Derive a stable request without copying model payloads into the queue."""
        principal = getattr(context, "principal", None)
        owner_id = str(getattr(principal, "principal_id", "") or "").strip()
        if not owner_id:
            raise ValueError("GPU admission requires an authenticated owner identity")
        request_id = str(getattr(context, "request_id", "") or "").strip()
        if not request_id:
            raise ValueError("GPU admission requires a stable request identity")
        job_id = str(getattr(context, "job_id", "") or "").strip() or request_id
        resolved_operation_id = str(operation_id or request_id).strip()
        resolved_parent = parent_job_id
        if resolved_parent is None:
            candidate_parent = str(getattr(context, "job_id", "") or "").strip()
            resolved_parent = candidate_parent if candidate_parent and candidate_parent != job_id else None
        return cls(
            operation_id=resolved_operation_id,
            job_id=job_id,
            owner_id=owner_id,
            parent_job_id=resolved_parent,
            priority=priority or priority_for_inference_context(context),
            deadline_at=float(getattr(context, "deadline_at")),
            runtime_path=str(getattr(context, "runtime_path", "") or ""),
            session_id=str(getattr(context, "session_id", "") or ""),
            capability_version=str(getattr(context, "capability_version", "") or ""),
            uncertain_on_error=(
                uncertain_on_error
                if uncertain_on_error is not None
                else getattr(context, "uncertain_on_error", None)
            ),
            data_digest=str(getattr(context, "data_digest", "") or ""),
            operator_session_id=str(getattr(principal, "operator_session_id", "") or ""),
        )


def priority_for_inference_context(context: Any) -> GpuPriority:
    """Map existing model-fabric workload metadata into the broker taxonomy."""
    runtime_path = str(getattr(context, "runtime_path", "") or "").strip().lower()
    workload = getattr(getattr(context, "workload", None), "value", getattr(context, "workload", ""))
    workload = str(workload or "").strip().lower()
    if runtime_path in {"chat_agent", "onboarding_agent", "orchestrator_agent"}:
        return GpuPriority.INTERACTIVE_CHAT
    from .caller_context import ROUTE_PREDECESSORS
    if ROUTE_PREDECESSORS.get(runtime_path) == "strategist_agent":
        # #1111: a route that moved off strategist_agent keeps its admission
        # priority; only its provenance (origin, workload label) changed.
        return GpuPriority.ACCEPTED_SCHEDULED_GOAL
    if workload == "interactive":
        return GpuPriority.INTERACTIVE_CHAT
    if workload == "vision" or runtime_path == "screenshot_image_analysis":
        return GpuPriority.SCREENSHOT_BACKGROUND
    if workload == "report" or runtime_path in {
        "context_window_summary",
        "session_consolidation",
        "session_title_generation",
    }:
        return GpuPriority.REPORTS_RESEARCH_MEMORY
    if runtime_path == "strategist_agent":
        return GpuPriority.ACCEPTED_SCHEDULED_GOAL
    return GpuPriority.REPORTS_RESEARCH_MEMORY


@dataclass(frozen=True, slots=True)
class GpuAdmissionReceipt:
    """Operator-safe state; no payload, prompt, credential, or provider output."""

    operation_id: str
    job_id: str
    owner_id: str
    priority: GpuPriority
    status: str
    queue_position: int | None
    active_operation_id: str | None
    fencing_token: int | None
    reason_code: str | None
    queued: int
    max_queued: int
    serial_gpu: bool = True
    parent_job_id: str | None = None
    runtime_path: str = ""
    cancel_requested: bool = False
    reconciliation_required: bool = False
    recovery_action: str | None = None
    deadline_exceeded: bool = False
    callback_completed: bool = False
    # Compatibility field retained for historical GPU-era receipts.  Active
    # OpenRouter execution reports the governed resource class explicitly so
    # operators do not mistake this process-local lane for a GPU dependency.
    resource_class: str = "remote_inference"
    serial_remote_inference: bool = True
    schema_version: str = GPU_ADMISSION_SCHEMA_VERSION
    capability_version: str = ""
    owner_outstanding: int = 0
    max_owner_outstanding: int | None = None
    cost_reserved_microusd: int = 0
    owner_cost_budget_microusd: int | None = None
    unknown_cost_outstanding: int = 0
    cost_settled_microusd: int | None = None
    preemption_requested: bool = False
    preemption_reason: str | None = None

    def __post_init__(self) -> None:
        if self.status not in GPU_ADMISSION_STATUSES:
            raise ValueError(f"unknown GPU admission status: {self.status}")
        if self.queue_position is not None and self.queue_position < 1:
            raise ValueError("queue position must be positive")
        if self.queued < 0 or self.max_queued < 1:
            raise ValueError("queue counts must be non-negative and bounded")
        if self.owner_outstanding < 0 or self.unknown_cost_outstanding < 0:
            raise ValueError("owner usage counts must be non-negative")
        if self.max_owner_outstanding is not None and self.max_owner_outstanding < 1:
            raise ValueError("max_owner_outstanding must be positive")
        if self.cost_reserved_microusd < 0:
            raise ValueError("cost reservation must be non-negative")
        if self.owner_cost_budget_microusd is not None and self.owner_cost_budget_microusd < 0:
            raise ValueError("owner cost budget must be non-negative")
        if self.cost_settled_microusd is not None and self.cost_settled_microusd < 0:
            raise ValueError("settled cost must be non-negative")

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "operation_id": self.operation_id,
            "job_id": self.job_id,
            "owner_id": self.owner_id,
            "parent_job_id": self.parent_job_id,
            "runtime_path": self.runtime_path,
            "priority": self.priority.value,
            "priority_rank": self.priority.rank,
            "status": self.status,
            "queue_position": self.queue_position,
            "active_operation_id": self.active_operation_id,
            "fencing_token": self.fencing_token,
            "reason_code": self.reason_code,
            "queued": self.queued,
            "max_queued": self.max_queued,
            "serial_gpu": self.serial_gpu,
            "resource_class": self.resource_class,
            "serial_remote_inference": self.serial_remote_inference,
            "cancel_requested": self.cancel_requested,
            "reconciliation_required": self.reconciliation_required,
            "recovery_action": self.recovery_action,
            "deadline_exceeded": self.deadline_exceeded,
            "callback_completed": self.callback_completed,
            "capability_version": self.capability_version,
            "owner_outstanding": self.owner_outstanding,
            "max_owner_outstanding": self.max_owner_outstanding,
            "cost_reserved_microusd": self.cost_reserved_microusd,
            "owner_cost_budget_microusd": self.owner_cost_budget_microusd,
            "unknown_cost_outstanding": self.unknown_cost_outstanding,
            "cost_settled_microusd": self.cost_settled_microusd,
            "preemption_requested": self.preemption_requested,
            "preemption_reason": self.preemption_reason,
            "operator_visible": True,
        }


@dataclass(frozen=True, slots=True)
class GpuAdmissionLease:
    """Active admission lease; the owner and token fence completion."""

    operation_id: str
    job_id: str
    owner_id: str
    fencing_token: int
    priority: GpuPriority
    preemption_event: asyncio.Event | threading.Event | None = None

    @property
    def preemption_requested(self) -> bool:
        return bool(self.preemption_event is not None and self.preemption_event.is_set())


_current_admission_lease: ContextVar[GpuAdmissionLease | None] = ContextVar(
    "gpu_admission_lease",
    default=None,
)


def current_admission_lease() -> GpuAdmissionLease | None:
    """Return the active admission lease bound to the current execution task/thread."""
    return _current_admission_lease.get()


def current_preemptible_lease() -> GpuAdmissionLease | None:
    """Return the active lease when cooperative preemption applies (rank <= ACCEPTED_SCHEDULED_GOAL)."""
    lease = current_admission_lease()
    if lease is not None and lease.priority.rank <= GpuPriority.ACCEPTED_SCHEDULED_GOAL.rank:
        return lease
    return None


def check_gpu_preemption(lease: GpuAdmissionLease | None = None) -> None:
    """Raise ``GpuPreemptedError`` when a preemptible lease has preemption requested."""
    active = current_preemptible_lease() if lease is None else lease
    if (
        active is not None
        and active.priority.rank <= GpuPriority.ACCEPTED_SCHEDULED_GOAL.rank
        and active.preemption_requested
    ):
        raise GpuPreemptedError(reason=GPU_PREEMPTED_BY_INTERACTIVE_REASON)


@dataclass(slots=True)
class _QueuedOperation:
    request: GpuAdmissionRequest
    sequence: int
    accepted_at: float
    clock_offset: float = 0.0
    watchdog: threading.Timer | None = None
    started_at: float | None = None
    finished_at: float | None = None
    status: str = "queued"
    fencing_token: int | None = None
    reason_code: str | None = None
    cancel_requested: bool = False
    reconciliation_required: bool = False
    recovery_action: str | None = None
    deadline_exceeded: bool = False
    callback_completed: bool = False
    cost_settled_microusd: int | None = None
    preemption_requested: bool = False
    preemption_reason: str | None = None
    preemption_event_async: asyncio.Event | None = None
    preemption_event_loop: asyncio.AbstractEventLoop | None = None
    preemption_event_sync: threading.Event | None = None


T = TypeVar("T")


class GpuAdmissionBroker(Generic[T]):
    """A bounded, FIFO-within-class, one-active-operation GPU broker."""

    admission_schema_version = GPU_ADMISSION_SCHEMA_VERSION
    resource_class = "remote_inference"
    serial_gpu = True
    serial_remote_inference = True
    uncertain_on_callback_error = False
    # A remote provider callback that has returned cannot produce a later
    # result; its only open question was its charge. Since #1284 Seraph never
    # holds the lane for a charge, so such a lease is freed once the callback
    # has finished. A callback that is still running keeps the lane (one in
    # flight). Local GPU callbacks keep the explicit reconciliation hold.
    release_completed_uncertain_callbacks = False

    def __init__(
        self,
        *,
        max_queued: int = 32,
        clock: Callable[[], float] | None = None,
        history_limit: int = 128,
        max_outstanding_per_owner: int | None = None,
        preemption_enabled: bool = False,
        aging_interval_seconds: float | None = DEFAULT_AGING_INTERVAL_SECONDS,
        max_aging_boost: int = DEFAULT_MAX_AGING_BOOST,
    ) -> None:
        if int(max_queued) < 1:
            raise ValueError("max_queued must be positive")
        if int(history_limit) < 1:
            raise ValueError("history_limit must be positive")
        if max_outstanding_per_owner is not None and int(max_outstanding_per_owner) < 1:
            raise ValueError("max_outstanding_per_owner must be positive")
        if aging_interval_seconds is not None and (
            not math.isfinite(float(aging_interval_seconds)) or float(aging_interval_seconds) <= 0
        ):
            raise ValueError("aging_interval_seconds must be positive")
        if int(max_aging_boost) < 0:
            raise ValueError("max_aging_boost must be non-negative")
        self.max_queued = int(max_queued)
        self.max_outstanding_per_owner = (
            None if max_outstanding_per_owner is None else int(max_outstanding_per_owner)
        )
        self._clock: Callable[[], float] = (
            clock if clock is not None else (lambda: get_clock().time())
        )
        self._history_limit = int(history_limit)
        self._preemption_enabled = bool(preemption_enabled)
        self._aging_interval_seconds: float | None = (
            None if aging_interval_seconds is None else float(aging_interval_seconds)
        )
        self._max_aging_boost = int(max_aging_boost)
        # Synchronous model callers may run in worker threads while async
        # callers use other event loops. Keep one thread-safe state gate so
        # both paths share the same admission lane.
        self._condition = threading.Condition()
        self._async_waiters: set[asyncio.Future[None]] = set()
        self._operations: dict[str, _QueuedOperation] = {}
        self._queue: list[str] = []
        self._active_operations: dict[str, _QueuedOperation] = {}
        self._active_tasks: dict[str, asyncio.Task[Any]] = {}
        self._active_operation_id: str | None = None
        self._active_task: asyncio.Task[Any] | None = None
        self._sequence = 0
        self._fencing_token = 0
        self._last_degraded_reason: str | None = None
        # Owner revocation is intentionally process-local.  Durable job
        # authority and restart adoption remain outside this admission lease.
        self._revoked_owners: set[str] = set()
        # Recovery authority is bootstrap state owned by this broker.  Callers
        # receive an opaque token from register_recovery_authority(); the
        # reconcile path never trusts a caller-supplied authority name.
        self._recovery_authority_tokens: dict[str, str] = {}
        self._recovery_registry_sealed = False

    def _sync_primary_active_locked(self) -> None:
        self._active_operation_id = next(iter(self._active_operations), None)
        self._active_task = (
            self._active_tasks.get(self._active_operation_id)
            if self._active_operation_id is not None
            else None
        )

    def _is_active_operation_locked(self, op_id: str) -> bool:
        return op_id in self._active_operations

    def _active_count_locked(self) -> int:
        return len(self._active_operations)

    def _max_inflight_limit(self) -> int:
        return int(getattr(self, "max_inflight", 1))

    def _interactive_reserve_limit(self) -> int:
        return int(getattr(self, "interactive_reserve", 0))

    def _can_acquire_locked(self, op_id: str) -> bool:
        return self._active_operation_id is None and self._select_next_locked() == op_id

    def _register_active_locked(self, operation: _QueuedOperation) -> None:
        self._active_operations[operation.request.operation_id] = operation
        self._sync_primary_active_locked()

    def _unregister_active_locked(self, operation_id: str) -> None:
        self._active_operations.pop(operation_id, None)
        self._active_tasks.pop(operation_id, None)
        self._sync_primary_active_locked()

    def _signal_preemption_locked(
        self,
        operation: _QueuedOperation,
        *,
        reason_code: str = GPU_PREEMPTED_BY_INTERACTIVE_REASON,
    ) -> None:
        operation.preemption_requested = True
        operation.preemption_reason = reason_code
        if operation.reason_code is None:
            operation.reason_code = reason_code
        if operation.preemption_event_sync is not None:
            operation.preemption_event_sync.set()
        async_event = operation.preemption_event_async
        if async_event is not None:
            loop = operation.preemption_event_loop
            if loop is not None and not loop.is_closed():
                try:
                    current_loop = asyncio.get_running_loop()
                except RuntimeError:
                    current_loop = None
                if loop.is_running() and loop is not current_loop:
                    try:
                        loop.call_soon_threadsafe(async_event.set)
                    except (RuntimeError, AttributeError):
                        pass
                else:
                    try:
                        async_event.set()
                    except (RuntimeError, AttributeError):
                        pass
            else:
                try:
                    async_event.set()
                except (RuntimeError, AttributeError):
                    pass

    def _maybe_signal_preemption_locked(self, request: GpuAdmissionRequest) -> None:
        if (
            not self._preemption_enabled
            or self._max_inflight_limit() != 1
            or request.priority is not GpuPriority.INTERACTIVE_CHAT
        ):
            return
        for active in self._active_operations.values():
            if (
                active.status == "running"
                and active.request.priority.rank <= GpuPriority.ACCEPTED_SCHEDULED_GOAL.rank
            ):
                self._signal_preemption_locked(active, reason_code=GPU_PREEMPTED_BY_INTERACTIVE_REASON)

    def preemption_event_for(self, operation_id: str) -> asyncio.Event | threading.Event | None:
        """Return the cooperative preemption event for an active operation, if any."""
        normalized = str(operation_id or "").strip()
        with self._condition:
            operation = self._active_operations.get(normalized)
            if operation is None:
                return None
            return operation.preemption_event_async or operation.preemption_event_sync

    def _preemption_reason_for_lease(self, lease: GpuAdmissionLease) -> str | None:
        with self._condition:
            operation = self._operations.get(lease.operation_id)
            if operation is not None and operation.preemption_requested:
                return operation.preemption_reason or GPU_PREEMPTED_BY_INTERACTIVE_REASON
            return None

    def register_recovery_authority(self, authority_id: str) -> str:
        """Register a non-revoked operator/service and issue an opaque token.

        Registration is a trusted broker bootstrap seam.  The returned token
        is the only recovery credential accepted by ``reconcile`` for a
        revoked operation owner; authority names are never accepted there.
        """
        normalized_authority = str(authority_id or "").strip()
        if not normalized_authority or len(normalized_authority) > 256:
            raise ValueError("authority_id is required and must be <= 256 characters")
        with self._condition:
            if self._recovery_registry_sealed:
                raise RuntimeError("recovery authority registration is bootstrap-only")
            if normalized_authority in self._revoked_owners:
                raise ValueError("recovery authority is revoked")
            for token, registered_authority in self._recovery_authority_tokens.items():
                if registered_authority == normalized_authority:
                    return token
            token = secrets.token_urlsafe(32)
            self._recovery_authority_tokens[token] = normalized_authority
            return token

    async def enqueue(
        self,
        request: GpuAdmissionRequest,
        *,
        now: float | None = None,
    ) -> GpuAdmissionReceipt:
        """Accept one bounded operation without invoking its provider callback."""
        clock_sample = self._clock()
        observed_at = clock_sample if now is None else float(now)
        with self._condition:
            return self._enqueue_locked(
                request,
                observed_at,
                clock_offset=clock_sample - observed_at,
            )

    def _enqueue_locked(
        self,
        request: GpuAdmissionRequest,
        observed_at: float,
        *,
        clock_offset: float = 0.0,
    ) -> GpuAdmissionReceipt:
        self._recovery_registry_sealed = True
        self._mark_active_deadline_locked()
        self._expire_locked(observed_at)
        existing = self._operations.get(request.operation_id)
        if existing is not None:
            if existing.request != request:
                raise GpuAdmissionIdentityError(
                    f"operation identity already belongs to a different request: {request.operation_id}"
                )
            if existing.status in {
                "blocked",
                "succeeded",
                "failed",
                "cancelled",
                "expired",
                "rejected",
            }:
                return self._receipt_locked(existing)
            raise GpuAdmissionIdentityError(
                f"operation is already admitted and active: {request.operation_id}"
            )
        if request.owner_id in self._revoked_owners:
            operation = self._record_terminal_locked(
                request,
                status="rejected",
                reason_code=GPU_OWNER_REVOCATION_REASON,
                observed_at=observed_at,
            )
            self._last_degraded_reason = GPU_OWNER_REVOCATION_REASON
            raise GpuAdmissionOwnerRevokedError(
                "GPU operation owner has been revoked",
                receipt=self._receipt_locked(operation),
            )
        if request.deadline_at <= observed_at:
            operation = self._record_terminal_locked(
                request, status="expired", reason_code="deadline_expired", observed_at=observed_at
            )
            self._last_degraded_reason = "deadline_expired"
            raise GpuAdmissionExpiredError(
                "GPU operation deadline expired before admission",
                receipt=self._receipt_locked(operation),
            )
        if len(self._queue) >= self.max_queued:
            operation = self._record_terminal_locked(
                request, status="rejected", reason_code="capacity_exhausted", observed_at=observed_at
            )
            self._last_degraded_reason = "capacity_exhausted"
            raise GpuAdmissionCapacityError(
                "GPU admission queue is full",
                receipt=self._receipt_locked(operation),
            )
        self._validate_admission_locked(request, observed_at)
        self._sequence += 1
        operation = _QueuedOperation(
            request=request,
            sequence=self._sequence,
            accepted_at=observed_at,
            clock_offset=clock_offset,
        )
        self._operations[request.operation_id] = operation
        self._queue.append(request.operation_id)
        # A newly accepted operation is a concrete recovery signal after
        # a transient rejection, expiry, or provider failure.  A blocked
        # active lease remains degraded until its provider result is
        # explicitly reconciled.
        if not any(active.status == "blocked" for active in self._active_operations.values()):
            self._last_degraded_reason = None
        self._maybe_signal_preemption_locked(request)
        self._notify_all_locked()
        return self._receipt_locked(operation)

    def _validate_admission_locked(
        self,
        request: GpuAdmissionRequest,
        observed_at: float,
    ) -> None:
        """Allow resource-specific brokers to reject before queue admission.

        The historical GPU broker has no additional admission policy.  Remote
        inference subclasses use this hook for owner and cost reservations;
        keeping the default empty preserves the legacy broker contract.
        """
        del request, observed_at

    async def acquire(self, operation_id: str, *, now: float | None = None) -> GpuAdmissionLease:
        """Claim the highest-priority ready operation, or wait until it is ready."""
        operation_id = str(operation_id or "").strip()
        initial_now = self._clock() if now is None else float(now)
        first_pass = True
        while True:
            with self._condition:
                self._mark_active_deadline_locked()
                observed_at = initial_now if first_pass else self._clock()
                first_pass = False
                self._expire_locked(observed_at)
                operation = self._operations.get(operation_id)
                if operation is None:
                    raise KeyError(operation_id)
                if operation.status != "queued":
                    self._raise_terminal_locked(operation)
                if self._can_acquire_locked(operation_id):
                    self._queue.remove(operation_id)
                    self._fencing_token += 1
                    operation.status = "running"
                    operation.started_at = observed_at
                    operation.fencing_token = self._fencing_token
                    async_event = asyncio.Event()
                    operation.preemption_event_async = async_event
                    operation.preemption_event_loop = asyncio.get_running_loop()
                    operation.preemption_event_sync = threading.Event()
                    self._register_active_locked(operation)
                    self._notify_all_locked()
                    return GpuAdmissionLease(
                        operation_id=operation_id,
                        job_id=operation.request.job_id,
                        owner_id=operation.request.owner_id,
                        fencing_token=self._fencing_token,
                        priority=operation.request.priority,
                        preemption_event=async_event,
                    )
                remaining = operation.request.deadline_at - self._clock()
                if remaining <= 0:
                    self._expire_locked(self._clock())
                    continue
                waiter = asyncio.get_running_loop().create_future()
                self._async_waiters.add(waiter)
            try:
                await asyncio.wait_for(waiter, timeout=remaining)
            except asyncio.TimeoutError:
                # The deadline remains the hard upper bound if a condition
                # notification races event-loop wake-up.
                continue
            finally:
                with self._condition:
                    self._async_waiters.discard(waiter)

    async def _before_release(self, lease: GpuAdmissionLease) -> bool:
        """Protected owner finalization, outside the broker condition lock."""
        return True

    def _before_release_sync(self, lease: GpuAdmissionLease) -> bool:
        return True

    async def release(
        self,
        lease: GpuAdmissionLease,
        *,
        outcome: str = "succeeded",
        reason_code: str | None = None,
        uncertain: bool = False,
    ) -> GpuAdmissionReceipt:
        """Release one lease, rejecting stale owners and fencing tokens."""
        if outcome not in {"succeeded", "failed", "cancelled"}:
            raise ValueError("GPU release outcome must be succeeded, failed, or cancelled")
        if reason_code is not None:
            reason_code = _normalize_reason_code(reason_code, field_name="reason_code")
        finalized = await self._before_release(lease)
        with self._condition:
            operation = self._operations.get(lease.operation_id)
            if (
                operation is None
                or not self._is_active_operation_locked(lease.operation_id)
                or operation.status not in {"running", "blocked"}
                or operation.request.owner_id != lease.owner_id
                or operation.request.job_id != lease.job_id
                or operation.fencing_token != lease.fencing_token
                or (operation.status == "blocked" and not operation.callback_completed)
            ):
                receipt = self._receipt_for_lease_locked(lease, reason_code="stale_owner_or_fencing_token")
                raise GpuAdmissionLeaseError("GPU lease owner or fencing token is stale", receipt=receipt)
            if not finalized:
                return self._hold_for_reconciliation_locked(operation,
                    reason_code="accounting_settlement_unavailable",
                    observed_at=self._observed_at_locked(operation))
            if operation.status == "blocked":
                return self._finish_blocked_callback_locked(operation)
            observed_at = self._observed_at_locked(operation)
            if uncertain:
                return self._hold_for_reconciliation_locked(
                    operation,
                    reason_code=(
                        operation.reason_code
                        if operation.cancel_requested and operation.reason_code
                        else reason_code or (
                            operation.preemption_reason or GPU_PREEMPTED_BY_INTERACTIVE_REASON
                            if operation.preemption_requested and outcome == "cancelled"
                            else "provider_result_uncertain"
                        )
                    ),
                    observed_at=observed_at,
                )
            if operation.request.deadline_at <= observed_at:
                return self._hold_for_reconciliation_locked(
                    operation,
                    reason_code="deadline_expired_after_callback",
                    observed_at=observed_at,
                )
            if operation.cancel_requested and self.uncertain_on_callback_error:
                return self._hold_for_reconciliation_locked(
                    operation,
                    reason_code=operation.reason_code or "provider_result_uncertain",
                    observed_at=observed_at,
                )
            if operation.cancel_requested:
                outcome = "cancelled"
                reason_code = operation.reason_code or reason_code or "cancelled"
            elif outcome == "cancelled" and reason_code is None:
                reason_code = (
                    operation.preemption_reason or GPU_PREEMPTED_BY_INTERACTIVE_REASON
                    if operation.preemption_requested
                    else "cancelled"
                )
            operation.status = outcome
            operation.reason_code = reason_code
            operation.cost_settled_microusd = None
            operation.finished_at = observed_at
            self._unregister_active_locked(lease.operation_id)
            if outcome != "succeeded":
                self._last_degraded_reason = reason_code or outcome
            elif not any(active.status == "blocked" for active in self._active_operations.values()):
                self._last_degraded_reason = None
            self._notify_all_locked()
            return self._receipt_locked(operation)

    async def cancel(
        self,
        operation_id: str,
        *,
        owner_id: str | None = None,
        fencing_token: int | None = None,
        reason_code: str = "cancelled",
        actual_cost_microusd: int | None = None,
    ) -> GpuAdmissionReceipt:
        """Cancel queued work; active work is marked for cancellation after release."""
        if actual_cost_microusd is not None and int(actual_cost_microusd) < 0:
            raise ValueError("actual_cost_microusd must be non-negative")
        normalized_reason = _normalize_reason_code(reason_code or "cancelled", field_name="reason_code")
        with self._condition:
            self._mark_active_deadline_locked()
            operation = self._operations.get(str(operation_id or "").strip())
            if operation is None:
                raise KeyError(operation_id)
            normalized_owner = None if owner_id is None else str(owner_id).strip()
            if operation.status == "queued":
                if normalized_owner is not None and normalized_owner != operation.request.owner_id:
                    receipt = self._receipt_locked(operation, reason_code="stale_owner_or_fencing_token")
                    raise GpuAdmissionLeaseError("GPU cancellation owner is stale", receipt=receipt)
                self._queue.remove(operation.request.operation_id)
                operation.status = "cancelled"
                operation.reason_code = normalized_reason
                operation.finished_at = self._clock()
                self._last_degraded_reason = normalized_reason
                self._notify_all_locked()
                return self._receipt_locked(operation)
            if operation.status == "running":
                if (
                    normalized_owner != operation.request.owner_id
                    or fencing_token is None
                    or operation.fencing_token != fencing_token
                ):
                    receipt = self._receipt_locked(operation, reason_code="stale_owner_or_fencing_token")
                    raise GpuAdmissionLeaseError(
                        "GPU cancellation owner or fencing token is stale",
                        receipt=receipt,
                    )
                if operation.request.owner_id in self._revoked_owners:
                    receipt = self._receipt_locked(operation, reason_code=GPU_OWNER_REVOCATION_REASON)
                    raise GpuAdmissionOwnerRevokedError(
                        "GPU operation owner has been revoked",
                        receipt=receipt,
                    )
                operation.cancel_requested = True
                operation.reason_code = normalized_reason
                self._cancel_task_for_operation_locked(operation.request.operation_id)
                self._notify_all_locked()
                return self._receipt_locked(operation)
            if operation.status == "blocked":
                if (
                    normalized_owner != operation.request.owner_id
                    or fencing_token is None
                    or operation.fencing_token != fencing_token
                ):
                    receipt = self._receipt_locked(operation, reason_code="stale_owner_or_fencing_token")
                    raise GpuAdmissionLeaseError(
                        "GPU cancellation owner or fencing token is stale",
                        receipt=receipt,
                    )
                if operation.request.owner_id in self._revoked_owners:
                    receipt = self._receipt_locked(operation, reason_code=GPU_OWNER_REVOCATION_REASON)
                    raise GpuAdmissionOwnerRevokedError(
                        "GPU operation owner has been revoked",
                        receipt=receipt,
                    )
                if not operation.callback_completed:
                    operation.cancel_requested = True
                    self._cancel_task_for_operation_locked(operation.request.operation_id)
                    self._notify_all_locked()
                    return self._receipt_locked(operation)
                return self._reconcile_locked(
                    operation,
                    outcome="cancelled",
                    reason_code=normalized_reason,
                    actual_cost_microusd=actual_cost_microusd,
                )
            return self._receipt_locked(operation)

    async def _cancel_owner_operations(
        self,
        owner_id: str,
        *,
        reason_code: str,
    ) -> tuple[GpuAdmissionReceipt, ...]:
        """Cancel one owner's queued work and request cancellation of active work.

        The owner identity is the scope of this operation.  Queued operations
        are removed atomically before any provider callback can be invoked.
        Running work is only marked for cooperative cancellation; the active
        lease remains occupied until its callback crosses the normal release
        or reconciliation boundary.  Repeating the same revocation returns
        its prior receipts so an operator can safely retry the control.
        """
        normalized_owner = str(owner_id or "").strip()
        normalized_reason = str(reason_code or "").strip()
        if not normalized_owner:
            raise ValueError("owner_id is required")
        if normalized_reason != GPU_OWNER_REVOCATION_REASON:
            raise ValueError("reason_code must be owner_revoked")
        with self._condition:
            self._mark_active_deadline_locked()
            self._revoked_owners.add(normalized_owner)
            matches = [
                operation
                for operation in self._operations.values()
                if operation.request.owner_id == normalized_owner
                and (
                    operation.status in {"queued", "running", "blocked"}
                    or (
                        operation.status == "cancelled"
                        and operation.reason_code == normalized_reason
                    )
                )
            ]
            matches.sort(key=lambda operation: operation.sequence)
            receipts: list[GpuAdmissionReceipt] = []
            for operation in matches:
                if operation.status == "queued":
                    self._queue.remove(operation.request.operation_id)
                    operation.status = "cancelled"
                    operation.reason_code = normalized_reason
                    operation.finished_at = self._clock()
                    self._last_degraded_reason = normalized_reason
                elif operation.status == "running":
                    operation.cancel_requested = True
                    operation.reason_code = normalized_reason
                    self._cancel_task_for_operation_locked(operation.request.operation_id)
                    self._last_degraded_reason = normalized_reason
                elif operation.status == "blocked" and not operation.callback_completed:
                    operation.cancel_requested = True
                    operation.reason_code = normalized_reason
                    self._cancel_task_for_operation_locked(operation.request.operation_id)
                    self._last_degraded_reason = normalized_reason
                receipts.append(self._receipt_locked(operation))
            if matches:
                self._notify_all_locked()
            return tuple(receipts)

    async def status(self) -> dict[str, object]:
        """Return an operator-safe broker receipt with no queued payloads."""
        with self._condition:
            self._mark_active_deadline_locked()
            self._expire_locked(self._clock())
            active = self._operations.get(self._active_operation_id or "")
            active_operations = [
                self._receipt_locked(operation).as_dict()
                for operation in self._active_operations.values()
            ]
            active_operation_ids = tuple(self._active_operations.keys())
            blocked_count = sum(
                1 for operation in self._active_operations.values() if operation.status == "blocked"
            )
            max_inflight = self._max_inflight_limit()
            interactive_reserve = self._interactive_reserve_limit()
            queued = [
                self._receipt_locked(self._operations[operation_id]).as_dict()
                for operation_id in sorted(
                    self._queue,
                    key=lambda item: self._sort_key_locked(self._operations[item]),
                )
            ]
            return {
                "schema_version": self.admission_schema_version,
                "resource_class": self.resource_class,
                "status": "degraded" if self._last_degraded_reason else "ready",
                "degraded": bool(self._last_degraded_reason),
                "degradation_code": self._last_degraded_reason,
                "serial_gpu": self.serial_gpu,
                "serial_remote_inference": self.serial_remote_inference,
                "max_active": max_inflight,
                "max_inflight": max_inflight,
                "interactive_reserve": interactive_reserve,
                "max_retries": int(getattr(self, "max_retries", 0)),
                "preemption_enabled": self._preemption_enabled,
                "active": self._receipt_locked(active).as_dict() if active is not None else None,
                "active_operations": active_operations,
                "active_operation_ids": active_operation_ids,
                "active_count": len(self._active_operations),
                "blocked_count": blocked_count,
                "queued": queued,
                "capacity": {
                    "max_queued": self.max_queued,
                    "queued": len(self._queue),
                    "available": max(self.max_queued - len(self._queue), 0),
                    "max_outstanding_per_owner": self.max_outstanding_per_owner,
                    "owners": self._owner_usage_locked(),
                },
                "operator_visible": True,
                "claim_boundary": "process_local_admission_lease; durable_job_repository_remains_canonical",
            }

    def receipt_for(self, operation_id: str) -> GpuAdmissionReceipt:
        """Return the latest operator-safe receipt for one admitted operation.

        Execution adapters use this readback after a callback returns because
        ``execute`` and ``stream`` intentionally return provider values or
        stream items rather than coupling callers to broker receipt objects.
        The read is fenced by the broker condition and never exposes queued
        payloads.
        """
        normalized_operation_id = str(operation_id or "").strip()
        if not normalized_operation_id:
            raise KeyError(operation_id)
        with self._condition:
            self._mark_active_deadline_locked()
            operation = self._operations.get(normalized_operation_id)
            if operation is None:
                raise KeyError(operation_id)
            return self._receipt_locked(operation)

    async def execute(
        self,
        request: GpuAdmissionRequest,
        operation: Callable[[], Awaitable[T]],
        *,
        now: float | None = None,
        uncertain_on_error: bool | None = None,
    ) -> T:
        """Run one awaited callback under the serial broker lease."""
        if uncertain_on_error is None:
            uncertain_on_error = (
                self.uncertain_on_callback_error
                if request.uncertain_on_error is None
                else bool(request.uncertain_on_error)
            )
        else:
            uncertain_on_error = bool(uncertain_on_error)
        await self.enqueue(request, now=now)
        try:
            lease = await self.acquire(request.operation_id, now=now)
        except asyncio.CancelledError:
            await asyncio.shield(self._cancel_after_wait(request))
            raise
        active_task = asyncio.current_task()
        self._bind_async_task(lease, active_task)
        self._start_deadline_watchdog(lease)
        cancellation_requests_at_start = (
            active_task.cancelling() if active_task is not None else 0
        )
        lease_token = _current_admission_lease.set(lease)
        try:
            result = await operation()
        except asyncio.CancelledError:
            _current_admission_lease.reset(lease_token)
            self._mark_callback_completed(lease)
            cancel_reason = self._preemption_reason_for_lease(lease) or "caller_cancelled"
            receipt = await asyncio.shield(
                self.release(
                    lease,
                    outcome="cancelled",
                    reason_code=cancel_reason,
                    uncertain=uncertain_on_error,
                )
            )
            if receipt.status == "blocked":
                raise GpuAdmissionUncertainError(
                    "GPU operation cancellation reached its deadline; reconciliation required",
                    receipt=receipt,
                )
            raise
        except GpuPreemptedError as error:
            _current_admission_lease.reset(lease_token)
            self._mark_callback_completed(lease)
            receipt = await asyncio.shield(
                self.release(
                    lease,
                    outcome="cancelled",
                    reason_code=error.reason,
                    uncertain=False,
                )
            )
            if receipt.status == "blocked":
                raise GpuAdmissionUncertainError(
                    "GPU operation preemption reached its deadline; reconciliation required",
                    receipt=receipt,
                ) from error
            raise
        except BaseException as error:
            _current_admission_lease.reset(lease_token)
            self._mark_callback_completed(lease)
            uncertain = _callback_error_uncertain(error, uncertain_on_error, request)
            receipt = await asyncio.shield(
                self.release(
                    lease,
                    outcome="failed",
                    reason_code=(
                        "provider_result_uncertain"
                        if uncertain
                        else "provider_failed"
                    ),
                    uncertain=uncertain,
                )
            )
            if receipt.status == "blocked":
                raise GpuAdmissionUncertainError(
                    "GPU operation completed after its deadline; reconciliation required",
                    receipt=receipt,
                ) from error
            raise
        _current_admission_lease.reset(lease_token)
        caller_cancelled = (
            active_task is not None
            and active_task.cancelling() > cancellation_requests_at_start
        )
        self._mark_callback_completed(lease)
        try:
            receipt = await self.release(
                lease,
                outcome="cancelled" if caller_cancelled else "succeeded",
                reason_code="caller_cancelled" if caller_cancelled else None,
            )
        except asyncio.CancelledError:
            cancel_reason = self._preemption_reason_for_lease(lease) or "caller_cancelled"
            await asyncio.shield(
                self.release(
                    lease,
                    outcome="cancelled",
                    reason_code=cancel_reason,
                    uncertain=uncertain_on_error,
                )
            )
            raise
        if receipt.status == "blocked":
            raise GpuAdmissionUncertainError(
                "GPU operation completed after its deadline; reconciliation required",
                receipt=receipt,
            )
        if receipt.status == "cancelled":
            raise GpuAdmissionCancelledError(
                "GPU operation was cancelled before completion",
                receipt=receipt,
            )
        return result

    def execute_sync(
        self,
        request: GpuAdmissionRequest,
        operation: Callable[[], T],
        *,
        now: float | None = None,
        uncertain_on_error: bool | None = None,
    ) -> T:
        """Run one blocking provider callback under the shared GPU lease.

        Synchronous model-fabric callers are expected to invoke this from a
        worker thread (for example through ``asyncio.to_thread``). The blocking
        path uses the same state and condition as async callers, without
        binding the shared broker to one event loop.
        """
        if uncertain_on_error is None:
            uncertain_on_error = (
                self.uncertain_on_callback_error
                if request.uncertain_on_error is None
                else bool(request.uncertain_on_error)
            )
        else:
            uncertain_on_error = bool(uncertain_on_error)
        clock_sample = self._clock()
        observed_at = clock_sample if now is None else float(now)
        with self._condition:
            self._enqueue_locked(
                request,
                observed_at,
                clock_offset=clock_sample - observed_at,
            )
        lease = self._acquire_sync(request.operation_id, now=now)
        self._start_deadline_watchdog(lease)
        lease_token = _current_admission_lease.set(lease)
        try:
            result = operation()
        except asyncio.CancelledError:
            _current_admission_lease.reset(lease_token)
            self._mark_callback_completed(lease)
            cancel_reason = self._preemption_reason_for_lease(lease) or "caller_cancelled"
            receipt = self._release_sync(
                lease,
                outcome="cancelled",
                reason_code=cancel_reason,
                uncertain=uncertain_on_error,
            )
            if receipt.status == "blocked":
                raise GpuAdmissionUncertainError(
                    "GPU operation cancellation reached its deadline; reconciliation required",
                    receipt=receipt,
                )
            raise
        except GpuPreemptedError as error:
            _current_admission_lease.reset(lease_token)
            self._mark_callback_completed(lease)
            receipt = self._release_sync(
                lease,
                outcome="cancelled",
                reason_code=error.reason,
                uncertain=False,
            )
            if receipt.status == "blocked":
                raise GpuAdmissionUncertainError(
                    "GPU operation preemption reached its deadline; reconciliation required",
                    receipt=receipt,
                ) from error
            raise
        except BaseException as error:
            _current_admission_lease.reset(lease_token)
            self._mark_callback_completed(lease)
            uncertain = _callback_error_uncertain(error, uncertain_on_error, request)
            receipt = self._release_sync(
                lease,
                outcome="failed",
                reason_code=(
                    "provider_result_uncertain"
                    if uncertain
                    else "provider_failed"
                ),
                uncertain=uncertain,
            )
            if receipt.status == "blocked":
                raise GpuAdmissionUncertainError(
                    "GPU operation completed after its deadline; reconciliation required",
                    receipt=receipt,
                ) from error
            raise
        _current_admission_lease.reset(lease_token)
        self._mark_callback_completed(lease)
        receipt = self._release_sync(lease, outcome="succeeded")
        if receipt.status == "blocked":
            raise GpuAdmissionUncertainError(
                "GPU operation completed after its deadline; reconciliation required",
                receipt=receipt,
            )
        if receipt.status == "cancelled":
            raise GpuAdmissionCancelledError(
                "GPU operation was cancelled before completion",
                receipt=receipt,
            )
        return result

    def _acquire_sync(
        self,
        operation_id: str,
        *,
        now: float | None = None,
    ) -> GpuAdmissionLease:
        operation_id = str(operation_id or "").strip()
        initial_now = self._clock() if now is None else float(now)
        first_pass = True
        with self._condition:
            while True:
                observed_at = initial_now if first_pass else self._clock()
                first_pass = False
                self._expire_locked(observed_at)
                operation = self._operations.get(operation_id)
                if operation is None:
                    raise KeyError(operation_id)
                if operation.status != "queued":
                    self._raise_terminal_locked(operation)
                if self._can_acquire_locked(operation_id):
                    self._queue.remove(operation_id)
                    self._fencing_token += 1
                    operation.status = "running"
                    operation.started_at = observed_at
                    operation.fencing_token = self._fencing_token
                    sync_event = threading.Event()
                    operation.preemption_event_sync = sync_event
                    self._register_active_locked(operation)
                    self._notify_all_locked()
                    return GpuAdmissionLease(
                        operation_id=operation_id,
                        job_id=operation.request.job_id,
                        owner_id=operation.request.owner_id,
                        fencing_token=self._fencing_token,
                        priority=operation.request.priority,
                        preemption_event=sync_event,
                    )
                remaining = operation.request.deadline_at - self._clock()
                if remaining <= 0:
                    self._expire_locked(self._clock())
                    continue
                self._condition.wait(timeout=remaining)

    def _release_sync(
        self,
        lease: GpuAdmissionLease,
        *,
        outcome: str = "succeeded",
        reason_code: str | None = None,
        uncertain: bool = False,
    ) -> GpuAdmissionReceipt:
        if outcome not in {"succeeded", "failed", "cancelled"}:
            raise ValueError("GPU release outcome must be succeeded, failed, or cancelled")
        if reason_code is not None:
            reason_code = _normalize_reason_code(reason_code, field_name="reason_code")
        finalized = self._before_release_sync(lease)
        with self._condition:
            operation = self._operations.get(lease.operation_id)
            if (
                operation is None
                or not self._is_active_operation_locked(lease.operation_id)
                or operation.status not in {"running", "blocked"}
                or operation.request.owner_id != lease.owner_id
                or operation.request.job_id != lease.job_id
                or operation.fencing_token != lease.fencing_token
                or (operation.status == "blocked" and not operation.callback_completed)
            ):
                receipt = self._receipt_for_lease_locked(lease, reason_code="stale_owner_or_fencing_token")
                raise GpuAdmissionLeaseError("GPU lease owner or fencing token is stale", receipt=receipt)
            if not finalized:
                return self._hold_for_reconciliation_locked(operation,
                    reason_code="accounting_settlement_unavailable",
                    observed_at=self._observed_at_locked(operation))
            if operation.status == "blocked":
                return self._finish_blocked_callback_locked(operation)
            observed_at = self._observed_at_locked(operation)
            if uncertain:
                return self._hold_for_reconciliation_locked(
                    operation,
                    reason_code=(
                        operation.reason_code
                        if operation.cancel_requested and operation.reason_code
                        else reason_code or (
                            operation.preemption_reason or GPU_PREEMPTED_BY_INTERACTIVE_REASON
                            if operation.preemption_requested and outcome == "cancelled"
                            else "provider_result_uncertain"
                        )
                    ),
                    observed_at=observed_at,
                )
            if operation.request.deadline_at <= observed_at:
                return self._hold_for_reconciliation_locked(
                    operation,
                    reason_code="deadline_expired_after_callback",
                    observed_at=observed_at,
                )
            if operation.cancel_requested and self.uncertain_on_callback_error:
                return self._hold_for_reconciliation_locked(
                    operation,
                    reason_code=operation.reason_code or "provider_result_uncertain",
                    observed_at=observed_at,
                )
            if operation.cancel_requested:
                outcome = "cancelled"
                reason_code = operation.reason_code or reason_code or "cancelled"
            elif outcome == "cancelled" and reason_code is None:
                reason_code = (
                    operation.preemption_reason or GPU_PREEMPTED_BY_INTERACTIVE_REASON
                    if operation.preemption_requested
                    else "cancelled"
                )
            operation.status = outcome
            operation.reason_code = reason_code
            operation.cost_settled_microusd = None
            operation.finished_at = observed_at
            self._unregister_active_locked(lease.operation_id)
            if outcome != "succeeded":
                self._last_degraded_reason = reason_code or outcome
            elif not any(active.status == "blocked" for active in self._active_operations.values()):
                self._last_degraded_reason = None
            self._notify_all_locked()
            return self._receipt_locked(operation)

    def _start_deadline_watchdog(self, lease: GpuAdmissionLease) -> None:
        """Start one timer that marks the active callback uncertain at deadline."""
        with self._condition:
            operation = self._operations.get(lease.operation_id)
            if (
                operation is None
                or not self._is_active_operation_locked(lease.operation_id)
                or operation.status != "running"
                or operation.request.owner_id != lease.owner_id
                or operation.request.job_id != lease.job_id
                or operation.fencing_token != lease.fencing_token
            ):
                receipt = self._receipt_for_lease_locked(
                    lease,
                    reason_code="stale_owner_or_fencing_token",
                )
                raise GpuAdmissionLeaseError(
                    "GPU lease owner or fencing token is stale",
                    receipt=receipt,
                )
            if operation.watchdog is not None:
                return
            delay = max(
                operation.request.deadline_at - self._observed_at_locked(operation),
                0.0,
            )
            timer = self._schedule_deadline_watchdog_locked(operation, delay)
        timer.start()

    def _schedule_deadline_watchdog_locked(
        self,
        operation: _QueuedOperation,
        delay: float,
    ) -> threading.Timer:
        timer = threading.Timer(
            max(float(delay), 0.0),
            self._deadline_watchdog,
            args=(operation.request.operation_id, operation.fencing_token),
        )
        timer.daemon = True
        operation.watchdog = timer
        return timer

    def _deadline_watchdog(
        self,
        operation_id: str,
        fencing_token: int | None,
    ) -> None:
        next_timer: threading.Timer | None = None
        with self._condition:
            operation = self._operations.get(operation_id)
            if (
                operation is None
                or not self._is_active_operation_locked(operation_id)
                or operation.status != "running"
                or operation.fencing_token != fencing_token
                or operation.callback_completed
            ):
                return
            operation.watchdog = None
            remaining = operation.request.deadline_at - self._observed_at_locked(operation)
            if remaining > 0:
                next_timer = self._schedule_deadline_watchdog_locked(operation, remaining)
            else:
                self._mark_deadline_exceeded_locked(operation)
        if next_timer is not None:
            next_timer.start()

    def _mark_active_deadline_locked(self) -> None:
        """Mark any overdue active callbacks without releasing their leases."""
        for operation in list(self._active_operations.values()):
            if (
                operation.status != "running"
                or operation.callback_completed
                or operation.watchdog is None
                or operation.request.deadline_at > self._observed_at_locked(operation)
            ):
                continue
            self._mark_deadline_exceeded_locked(operation)

    def _mark_deadline_exceeded_locked(self, operation: _QueuedOperation) -> None:
        operation.status = "blocked"
        operation.reason_code = GPU_ACTIVE_DEADLINE_REASON
        operation.reconciliation_required = True
        operation.recovery_action = GPU_RECONCILIATION_ACTION
        operation.deadline_exceeded = True
        # Async providers receive a cooperative cancellation request. Sync
        # providers have no safe thread interrupt; their callback must return
        # before the lease can be reconciled.
        active_task = self._active_tasks.get(operation.request.operation_id)
        if active_task is not None:
            operation.cancel_requested = True
        self._last_degraded_reason = GPU_ACTIVE_DEADLINE_REASON
        self._notify_all_locked()
        if active_task is not None:
            self._cancel_task_for_operation_locked(operation.request.operation_id)

    def _mark_callback_completed(self, lease: GpuAdmissionLease) -> None:
        """Close the callback boundary before attempting to release its lease."""
        with self._condition:
            operation = self._operations.get(lease.operation_id)
            if (
                operation is None
                or not self._is_active_operation_locked(lease.operation_id)
                or operation.status not in {"running", "blocked"}
                or operation.request.owner_id != lease.owner_id
                or operation.request.job_id != lease.job_id
                or operation.fencing_token != lease.fencing_token
            ):
                receipt = self._receipt_for_lease_locked(
                    lease,
                    reason_code="stale_owner_or_fencing_token",
                )
                raise GpuAdmissionLeaseError(
                    "GPU lease owner or fencing token is stale",
                    receipt=receipt,
                )
            operation.callback_completed = True
            self._cancel_watchdog_locked(operation)

    def _cancel_watchdog_locked(self, operation: _QueuedOperation) -> None:
        timer = operation.watchdog
        operation.watchdog = None
        if timer is not None:
            timer.cancel()

    def _finish_blocked_callback_locked(
        self,
        operation: _QueuedOperation,
    ) -> GpuAdmissionReceipt:
        if self.release_completed_uncertain_callbacks:
            return self._release_completed_callback_locked(
                operation, reason_code=operation.reason_code or "provider_result_uncertain")
        operation.finished_at = self._observed_at_locked(operation)
        self._cancel_watchdog_locked(operation)
        self._active_tasks.pop(operation.request.operation_id, None)
        self._sync_primary_active_locked()
        self._notify_all_locked()
        return self._receipt_locked(operation)

    def _release_completed_callback_locked(
        self,
        operation: _QueuedOperation,
        *,
        reason_code: str,
    ) -> GpuAdmissionReceipt:
        """Free the lane for a returned remote callback whose outcome is uncertain.

        The operation keeps its ``blocked`` status and reason, so the caller
        still sees an uncertain outcome (and adopts nothing), but it holds
        neither the lane nor its owner's outstanding slot, and no charge has to
        be supplied to release it (ADR-037, #1284).
        """
        operation.status = "blocked"
        operation.reason_code = reason_code
        operation.reconciliation_required = False
        operation.recovery_action = None
        operation.callback_completed = True
        self._cancel_watchdog_locked(operation)
        operation.finished_at = self._observed_at_locked(operation)
        self._unregister_active_locked(operation.request.operation_id)
        self._last_degraded_reason = reason_code
        self._notify_all_locked()
        return self._receipt_locked(operation)

    def _observed_at_locked(self, operation: _QueuedOperation) -> float:
        """Read the current broker clock in the request's timestamp domain."""
        return self._clock() - operation.clock_offset

    def _hold_for_reconciliation_locked(
        self,
        operation: _QueuedOperation,
        *,
        reason_code: str,
        observed_at: float,
    ) -> GpuAdmissionReceipt:
        """Keep a late callback's lease until its provider result is reconciled.

        A remote broker frees the lane instead, including when the durable
        settlement write failed: no charge is needed to release it, and the
        durable request record (still ``contact_started``) keeps the operation
        from being reserved or contacted again, and is classified as an unknown
        external effect by restart recovery (at-most-once, ADR-037, #1284).
        """
        if self.release_completed_uncertain_callbacks:
            operation.deadline_exceeded = operation.deadline_exceeded or reason_code.startswith("deadline_")
            return self._release_completed_callback_locked(operation, reason_code=reason_code)
        operation.status = "blocked"
        operation.reason_code = reason_code
        operation.reconciliation_required = True
        operation.recovery_action = GPU_RECONCILIATION_ACTION
        operation.deadline_exceeded = True
        operation.callback_completed = True
        self._cancel_watchdog_locked(operation)
        operation.finished_at = observed_at
        # The callback has returned to this release boundary, but the provider
        # result remains uncertain. Keep this slot occupied in _active_operations
        # so its own fault state stays fenced until reconciliation resolves it.
        self._active_tasks.pop(operation.request.operation_id, None)
        self._sync_primary_active_locked()
        self._last_degraded_reason = reason_code
        self._notify_all_locked()
        return self._receipt_locked(operation)

    def _reconcile_locked(
        self,
        operation: _QueuedOperation,
        *,
        outcome: str,
        reason_code: str,
        actual_cost_microusd: int | None = None,
    ) -> GpuAdmissionReceipt:
        operation.status = outcome
        operation.reason_code = reason_code
        operation.cost_settled_microusd = (
            None if actual_cost_microusd is None else int(actual_cost_microusd)
        )
        operation.reconciliation_required = False
        operation.recovery_action = None
        self._cancel_watchdog_locked(operation)
        operation.finished_at = self._clock()
        self._unregister_active_locked(operation.request.operation_id)
        if outcome == "succeeded":
            if not any(active.status == "blocked" for active in self._active_operations.values()):
                self._last_degraded_reason = None
        else:
            self._last_degraded_reason = reason_code
        self._notify_all_locked()
        return self._receipt_locked(operation)

    async def reconcile(
        self,
        operation_id: str,
        *,
        owner_id: str,
        job_id: str,
        fencing_token: int,
        recovery_authority_token: str | None = None,
        outcome: str = "failed",
        reason_code: str = "provider_result_reconciled",
        actual_cost_microusd: int | None = None,
    ) -> GpuAdmissionReceipt:
        """Resolve a blocked callback before the broker admits follow-on work.

        ``owner_id``, ``job_id``, and ``fencing_token`` identify the exact
        blocked attempt.  A revoked owner cannot settle its own uncertain
        result; a broker-registered, non-revoked recovery authority must
        present its opaque token through ``recovery_authority_token``.
        """
        if outcome not in {"succeeded", "failed", "cancelled"}:
            raise ValueError("GPU reconciliation outcome is not supported")
        if actual_cost_microusd is not None and int(actual_cost_microusd) < 0:
            raise ValueError("actual_cost_microusd must be non-negative")
        normalized_operation_id = str(operation_id or "").strip()
        normalized_owner = str(owner_id or "").strip()
        normalized_job = str(job_id or "").strip()
        normalized_recovery_token = (
            None if recovery_authority_token is None else str(recovery_authority_token).strip()
        )
        if not normalized_operation_id or not normalized_owner or not normalized_job:
            raise GpuAdmissionLeaseError(
                "GPU reconciliation requires operation, job, and owner identities",
                receipt=self._receipt_for_missing_lease(
                    operation_id=normalized_operation_id,
                    job_id=normalized_job,
                    owner_id=normalized_owner,
                    fencing_token=fencing_token,
                ),
            )
        normalized_reason = _normalize_reason_code(reason_code, field_name="reason_code")
        with self._condition:
            operation = self._operations.get(normalized_operation_id)
            if operation is None:
                raise KeyError(operation_id)
            if (
                operation.status != "blocked"
                or not self._is_active_operation_locked(normalized_operation_id)
                or operation.request.owner_id != normalized_owner
                or operation.request.job_id != normalized_job
                or operation.fencing_token != fencing_token
            ):
                receipt = self._receipt_locked(
                    operation,
                    reason_code="stale_owner_or_fencing_token",
                )
                raise GpuAdmissionLeaseError(
                    "GPU reconciliation owner or fencing token is stale",
                    receipt=receipt,
                )
            if operation.request.owner_id in self._revoked_owners:
                recovery_authority = self._recovery_authority_tokens.get(normalized_recovery_token or "")
                if recovery_authority is None or recovery_authority in self._revoked_owners:
                    receipt = self._receipt_locked(
                        operation,
                        reason_code=GPU_OWNER_REVOCATION_REASON,
                    )
                    raise GpuAdmissionOwnerRevokedError(
                        "GPU operation owner has been revoked",
                        receipt=receipt,
                    )
            elif normalized_recovery_token is not None:
                receipt = self._receipt_locked(
                    operation,
                    reason_code="stale_owner_or_fencing_token",
                )
                raise GpuAdmissionLeaseError(
                    "GPU reconciliation recovery owner is not required",
                    receipt=receipt,
                )
            if not operation.callback_completed:
                receipt = self._receipt_locked(
                    operation,
                    reason_code=GPU_CALLBACK_RUNNING_REASON,
                )
                raise GpuAdmissionLeaseError(
                    "GPU reconciliation is deferred until the provider callback completes",
                    receipt=receipt,
                )
            return self._reconcile_locked(
                operation,
                outcome=outcome,
                reason_code=normalized_reason,
                actual_cost_microusd=actual_cost_microusd,
            )

    async def stream(
        self,
        request: GpuAdmissionRequest,
        operation: Callable[[], AsyncIterator[T]],
        *,
        now: float | None = None,
        uncertain_on_error: bool | None = None,
    ) -> AsyncIterator[T]:
        """Yield a streaming callback while retaining the serial GPU lease."""
        if uncertain_on_error is None:
            uncertain_on_error = (
                self.uncertain_on_callback_error
                if request.uncertain_on_error is None
                else bool(request.uncertain_on_error)
            )
        else:
            uncertain_on_error = bool(uncertain_on_error)
        await self.enqueue(request, now=now)
        try:
            lease = await self.acquire(request.operation_id, now=now)
        except asyncio.CancelledError:
            await asyncio.shield(self._cancel_after_wait(request))
            raise
        active_task = asyncio.current_task()
        self._bind_async_task(lease, active_task)
        cancellation_requests_at_start = (
            active_task.cancelling() if active_task is not None else 0
        )
        stream_iterator: AsyncIterator[T] | None = None
        self._start_deadline_watchdog(lease)
        lease_token = _current_admission_lease.set(lease)
        try:
            stream_iterator = operation()
            async for item in stream_iterator:
                yield item
        except GpuPreemptedError as error:
            _current_admission_lease.reset(lease_token)
            await self._close_stream_iterator(stream_iterator)
            self._mark_callback_completed(lease)
            receipt = await asyncio.shield(
                self.release(
                    lease,
                    outcome="cancelled",
                    reason_code=error.reason,
                    uncertain=False,
                )
            )
            if receipt.status == "blocked":
                raise GpuAdmissionUncertainError(
                    "GPU stream preemption reached its deadline; reconciliation required",
                    receipt=receipt,
                ) from error
            raise
        except BaseException as error:
            _current_admission_lease.reset(lease_token)
            await self._close_stream_iterator(stream_iterator)
            self._mark_callback_completed(lease)
            uncertain = _callback_error_uncertain(error, uncertain_on_error, request)
            if isinstance(error, (asyncio.CancelledError, GeneratorExit)):
                cancel_reason = self._preemption_reason_for_lease(lease) or "caller_cancelled"
                receipt = await asyncio.shield(
                    self.release(
                        lease,
                        outcome="cancelled",
                        reason_code=cancel_reason,
                        uncertain=uncertain_on_error,
                    )
                )
            else:
                receipt = await asyncio.shield(
                    self.release(
                        lease,
                        outcome="failed",
                        reason_code=(
                            "provider_result_uncertain"
                            if uncertain
                            else "provider_failed"
                        ),
                        uncertain=uncertain,
                    )
                )
            if receipt.status == "blocked":
                raise GpuAdmissionUncertainError(
                    "GPU stream completed after its deadline; reconciliation required",
                    receipt=receipt,
                ) from error
            raise
        _current_admission_lease.reset(lease_token)
        await self._close_stream_iterator(stream_iterator)
        self._mark_callback_completed(lease)
        caller_cancelled = (
            active_task is not None
            and active_task.cancelling() > cancellation_requests_at_start
        )
        try:
            receipt = await self.release(
                lease,
                outcome="cancelled" if caller_cancelled else "succeeded",
                reason_code="caller_cancelled" if caller_cancelled else None,
            )
        except asyncio.CancelledError:
            cancel_reason = self._preemption_reason_for_lease(lease) or "caller_cancelled"
            await asyncio.shield(
                self.release(
                    lease,
                    outcome="cancelled",
                    reason_code=cancel_reason,
                    uncertain=uncertain_on_error,
                )
            )
            raise
        if receipt.status == "blocked":
            raise GpuAdmissionUncertainError(
                "GPU stream completed after its deadline; reconciliation required",
                receipt=receipt,
            )
        if receipt.status == "cancelled":
            raise GpuAdmissionCancelledError(
                "GPU stream was cancelled before completion",
                receipt=receipt,
            )

    async def reset(self) -> None:
        """Clear process-local state for isolated tests or a controlled restart."""
        with self._condition:
            if self._active_operations:
                raise RuntimeError("cannot reset an active GPU admission lease")
            self._operations.clear()
            self._queue.clear()
            self._active_operations.clear()
            self._active_tasks.clear()
            self._active_operation_id = None
            self._active_task = None
            self._last_degraded_reason = None
            self._revoked_owners.clear()
            self._recovery_authority_tokens.clear()
            self._recovery_registry_sealed = False
            self._notify_all_locked()

    async def _cancel_after_wait(
        self,
        request: GpuAdmissionRequest,
    ) -> GpuAdmissionReceipt | None:
        """Clean up a request whose caller was cancelled while waiting."""
        with self._condition:
            operation = self._operations.get(request.operation_id)
            if operation is None:
                return None
            if operation.request != request:
                return self._receipt_locked(operation, reason_code="stale_owner_or_fencing_token")
            if operation.status == "queued":
                self._queue.remove(operation.request.operation_id)
                operation.status = "cancelled"
                operation.reason_code = "caller_cancelled"
                operation.finished_at = self._clock()
                self._last_degraded_reason = "caller_cancelled"
                self._notify_all_locked()
                return self._receipt_locked(operation)
            if operation.status == "running" and operation.request.owner_id == request.owner_id:
                if self._active_tasks.get(operation.request.operation_id) is None:
                    # Cancellation can race the hand-off immediately after
                    # acquire() claims the slot.  No callback has started
                    # before execute()/stream() binds its task, so close the
                    # lease here instead of leaving an orphaned active slot.
                    operation.status = "cancelled"
                    operation.reason_code = "caller_cancelled"
                    operation.finished_at = self._clock()
                    self._unregister_active_locked(operation.request.operation_id)
                    self._last_degraded_reason = "caller_cancelled"
                else:
                    operation.cancel_requested = True
                    operation.reason_code = "caller_cancelled"
                    self._cancel_task_for_operation_locked(operation.request.operation_id)
                self._notify_all_locked()
            return self._receipt_locked(operation)

    async def _close_stream_iterator(self, iterator: AsyncIterator[T] | None) -> None:
        """Close an async provider iterator when its consumer is cancelled."""
        close = getattr(iterator, "aclose", None)
        if not callable(close):
            return
        try:
            await asyncio.shield(close())
        except BaseException:
            # Preserve the provider/consumer error.  Async task cancellation is
            # cooperative; a non-compliant iterator remains a documented risk.
            return

    def _notify_all_locked(self) -> None:
        self._condition.notify_all()
        waiters = tuple(self._async_waiters)
        self._async_waiters.clear()
        for waiter in waiters:
            if waiter.done():
                continue
            try:
                loop = waiter.get_loop()
                if loop.is_closed():
                    continue
                loop.call_soon_threadsafe(self._resolve_async_waiter, waiter)
            except (RuntimeError, AttributeError):
                # The owning event loop may be shutting down while a sync
                # caller releases the shared lease. State remains authoritative
                # under the condition; a future waiter will re-check it.
                continue

    @staticmethod
    def _resolve_async_waiter(waiter: asyncio.Future[None]) -> None:
        if not waiter.done():
            waiter.set_result(None)

    def _bind_async_task(
        self,
        lease: GpuAdmissionLease,
        task: asyncio.Task[Any] | None,
    ) -> None:
        """Bind the callback task atomically, closing a cancelled hand-off."""
        with self._condition:
            operation = self._operations.get(lease.operation_id)
            if (
                operation is None
                or not self._is_active_operation_locked(lease.operation_id)
                or operation.status != "running"
                or operation.request.owner_id != lease.owner_id
                or operation.request.job_id != lease.job_id
                or operation.fencing_token != lease.fencing_token
            ):
                receipt = self._receipt_for_lease_locked(
                    lease,
                    reason_code="stale_owner_or_fencing_token",
                )
                raise GpuAdmissionLeaseError(
                    "GPU lease owner or fencing token is stale",
                    receipt=receipt,
                )
            if operation.cancel_requested:
                operation.status = "cancelled"
                operation.reason_code = operation.reason_code or "cancelled"
                operation.finished_at = self._clock()
                self._unregister_active_locked(lease.operation_id)
                self._last_degraded_reason = operation.reason_code
                self._notify_all_locked()
                receipt = self._receipt_locked(operation)
                raise GpuAdmissionCancelledError(
                    "GPU operation was cancelled before provider invocation",
                    receipt=receipt,
                )
            if task is not None:
                self._active_tasks[lease.operation_id] = task
            else:
                self._active_tasks.pop(lease.operation_id, None)
            self._sync_primary_active_locked()

    def _cancel_task_for_operation_locked(self, operation_id: str) -> None:
        task = self._active_tasks.get(operation_id)
        if task is None:
            return
        try:
            loop = task.get_loop()
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            if loop.is_running() and loop is not current_loop:
                loop.call_soon_threadsafe(task.cancel)
            else:
                task.cancel()
        except (RuntimeError, AttributeError):
            task.cancel()

    def _cancel_active_task(self) -> None:
        for operation_id in tuple(self._active_tasks):
            self._cancel_task_for_operation_locked(operation_id)

    def _effective_priority_rank_locked(self, operation: _QueuedOperation) -> int:
        base_rank = operation.request.priority.rank
        if (
            operation.request.priority is GpuPriority.INTERACTIVE_CHAT
            or self._aging_interval_seconds is None
            or self._max_aging_boost <= 0
        ):
            return base_rank
        waited = max(0.0, self._observed_at_locked(operation) - operation.accepted_at)
        boost = min(int(waited // self._aging_interval_seconds), self._max_aging_boost)
        return min(base_rank + boost, GpuPriority.APPROVED_OPERATOR.rank)

    def _select_next_locked(self) -> str | None:
        if not self._queue:
            return None
        return min(self._queue, key=lambda item: self._sort_key_locked(self._operations[item]))

    def _sort_key_locked(self, operation: _QueuedOperation) -> tuple[int, int]:
        return (-self._effective_priority_rank_locked(operation), operation.sequence)

    def _expire_locked(self, observed_at: float) -> None:
        expired = [
            operation_id
            for operation_id in self._queue
            if self._operations[operation_id].request.deadline_at <= observed_at
        ]
        for operation_id in expired:
            operation = self._operations[operation_id]
            self._queue.remove(operation_id)
            operation.status = "expired"
            operation.reason_code = "deadline_expired"
            operation.finished_at = observed_at
            self._last_degraded_reason = "deadline_expired"
        if expired:
            self._notify_all_locked()

    def _record_terminal_locked(
        self,
        request: GpuAdmissionRequest,
        *,
        status: str,
        reason_code: str,
        observed_at: float,
    ) -> _QueuedOperation:
        self._sequence += 1
        operation = _QueuedOperation(
            request=request,
            sequence=self._sequence,
            accepted_at=observed_at,
            finished_at=observed_at,
            status=status,
            reason_code=reason_code,
        )
        self._operations[request.operation_id] = operation
        self._trim_history_locked()
        return operation

    def _trim_history_locked(self) -> None:
        if len(self._operations) <= self._history_limit:
            return
        removable = [
            operation_id
            for operation_id, operation in self._operations.items()
            if (
                not self._is_active_operation_locked(operation_id)
                and operation_id not in self._queue
                and operation.status != "queued"
            )
        ]
        for operation_id in sorted(
            removable,
            key=lambda item: self._operations[item].sequence,
        )[: max(len(self._operations) - self._history_limit, 0)]:
            self._operations.pop(operation_id, None)

    def _raise_terminal_locked(self, operation: _QueuedOperation) -> None:
        receipt = self._receipt_locked(operation)
        if operation.status == "blocked":
            raise GpuAdmissionUncertainError(
                "GPU operation is blocked pending provider reconciliation",
                receipt=receipt,
            )
        if operation.status == "expired":
            raise GpuAdmissionExpiredError("GPU operation deadline expired while queued", receipt=receipt)
        if operation.status == "cancelled":
            raise GpuAdmissionCancelledError(
                "GPU operation was cancelled before provider invocation",
                receipt=receipt,
            )
        if operation.status == "rejected":
            if operation.reason_code == GPU_OWNER_REVOCATION_REASON:
                raise GpuAdmissionOwnerRevokedError(
                    "GPU operation owner has been revoked",
                    receipt=receipt,
                )
            if operation.reason_code == GPU_OWNER_CAPACITY_REASON:
                raise GpuAdmissionOwnerCapacityError(
                    "GPU operation was rejected at the owner outstanding limit",
                    receipt=receipt,
                )
            raise GpuAdmissionCapacityError("GPU operation was rejected at admission", receipt=receipt)
        if operation.status == "running":
            raise GpuAdmissionIdentityError("GPU operation is already claimed")
        raise GpuAdmissionIdentityError(f"GPU operation is already terminal: {operation.status}")

    def _receipt_locked(
        self,
        operation: _QueuedOperation | None,
        *,
        reason_code: str | None = None,
    ) -> GpuAdmissionReceipt:
        if operation is None:
            raise KeyError("missing operation")
        queue_position = None
        if operation.request.operation_id in self._queue:
            ordered = sorted(self._queue, key=lambda item: self._sort_key_locked(self._operations[item]))
            queue_position = ordered.index(operation.request.operation_id) + 1
        owner_usage = self._owner_usage_locked().get(operation.request.owner_id, {})
        return GpuAdmissionReceipt(
            operation_id=operation.request.operation_id,
            job_id=operation.request.job_id,
            owner_id=operation.request.owner_id,
            parent_job_id=operation.request.parent_job_id,
            runtime_path=operation.request.runtime_path,
            priority=operation.request.priority,
            status=operation.status,
            queue_position=queue_position,
            active_operation_id=self._active_operation_id,
            fencing_token=operation.fencing_token,
            reason_code=reason_code if reason_code is not None else operation.reason_code,
            queued=len(self._queue),
            max_queued=self.max_queued,
            serial_gpu=self.serial_gpu,
            resource_class=self.resource_class,
            serial_remote_inference=self.serial_remote_inference,
            schema_version=self.admission_schema_version,
            capability_version=operation.request.capability_version,
            owner_outstanding=int(owner_usage.get("outstanding", 0)),
            max_owner_outstanding=self.max_outstanding_per_owner,
            cancel_requested=operation.cancel_requested,
            reconciliation_required=operation.reconciliation_required,
            recovery_action=operation.recovery_action,
            deadline_exceeded=operation.deadline_exceeded,
            callback_completed=operation.callback_completed,
            cost_settled_microusd=operation.cost_settled_microusd,
            preemption_requested=operation.preemption_requested,
            preemption_reason=operation.preemption_reason,
        )

    def _owner_usage_locked(self) -> dict[str, dict[str, int]]:
        """Aggregate only live operations; terminal history never reserves capacity."""
        usage: dict[str, dict[str, int]] = {}
        for operation in self._operations.values():
            if operation.status not in {"queued", "running", "blocked"}:
                continue
            if (operation.status == "blocked" and self.release_completed_uncertain_callbacks
                    and not self._is_active_operation_locked(operation.request.operation_id)):
                # A released uncertain remote result holds nothing (#1284).
                continue
            owner = operation.request.owner_id
            current = usage.setdefault(owner, {"outstanding": 0})
            current["outstanding"] += 1
        return usage

    def _receipt_for_missing_lease(
        self,
        *,
        operation_id: str,
        job_id: str | None = None,
        owner_id: str,
        fencing_token: int | None,
    ) -> GpuAdmissionReceipt:
        """Build a safe error receipt when reconciliation identity is absent."""
        return GpuAdmissionReceipt(
            operation_id=operation_id or "unknown",
            job_id=job_id or operation_id or "unknown",
            owner_id=owner_id or "unknown",
            priority=GpuPriority.REPORTS_RESEARCH_MEMORY,
            status="failed",
            queue_position=None,
            active_operation_id=self._active_operation_id,
            fencing_token=fencing_token,
            reason_code="stale_owner_or_fencing_token",
            queued=len(self._queue),
            max_queued=self.max_queued,
            serial_gpu=self.serial_gpu,
            resource_class=self.resource_class,
            serial_remote_inference=self.serial_remote_inference,
            schema_version=self.admission_schema_version,
            max_owner_outstanding=self.max_outstanding_per_owner,
            )

    def _receipt_for_lease_locked(
        self,
        lease: GpuAdmissionLease,
        *,
        reason_code: str,
    ) -> GpuAdmissionReceipt:
        operation = self._operations.get(lease.operation_id)
        if operation is not None:
            return self._receipt_locked(operation, reason_code=reason_code)
        return GpuAdmissionReceipt(
            operation_id=lease.operation_id,
            job_id=lease.job_id,
            owner_id=lease.owner_id,
            priority=lease.priority,
            status="failed",
            queue_position=None,
            active_operation_id=self._active_operation_id,
            fencing_token=lease.fencing_token,
            reason_code=reason_code,
            queued=len(self._queue),
            max_queued=self.max_queued,
            serial_gpu=self.serial_gpu,
            resource_class=self.resource_class,
            serial_remote_inference=self.serial_remote_inference,
            schema_version=self.admission_schema_version,
            capability_version="",
            max_owner_outstanding=self.max_outstanding_per_owner,
        )


gpu_admission_broker: GpuAdmissionBroker[Any] = GpuAdmissionBroker()


__all__ = [
    "DEFAULT_AGING_INTERVAL_SECONDS",
    "DEFAULT_MAX_AGING_BOOST",
    "GPU_ADMISSION_SCHEMA_VERSION",
    "GPU_ADMISSION_STATUSES",
    "GPU_OWNER_CAPACITY_REASON",
    "GPU_OWNER_BUDGET_REASON",
    "GPU_OWNER_REVOCATION_REASON",
    "GPU_PREEMPTED_BY_INTERACTIVE_REASON",
    "GpuAdmissionBroker",
    "GpuAdmissionCapacityError",
    "GpuAdmissionOwnerRevokedError",
    "GpuAdmissionCancelledError",
    "GpuAdmissionError",
    "GpuAdmissionExpiredError",
    "GpuAdmissionUncertainError",
    "GpuAdmissionIdentityError",
    "GpuAdmissionOwnerCapacityError",
    "GpuAdmissionOwnerBudgetError",
    "GpuAdmissionLease",
    "GpuAdmissionLeaseError",
    "GpuAdmissionReceipt",
    "GpuAdmissionRequest",
    "GpuPreemptedError",
    "GpuPriority",
    "check_gpu_preemption",
    "current_admission_lease",
    "current_preemptible_lease",
    "gpu_admission_broker",
    "priority_for_inference_context",
]

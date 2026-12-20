"""Contracts, typed capability input models, registry, and pure helpers for WorkBoardDispatcher."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sys
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping, NoReturn, cast
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlmodel import col, select

from config.settings import settings
from src.approval.repository import approval_repository
from src.artifacts.registry import artifact_id_for
from src.auth.service import AuthFailure, authenticate_session
from src.db.engine import get_session
from src.db.models import (
    Goal,
    WorkBoardAttempt,
    WorkBoardInputArtifact,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.goals.repository import deserialize_admission_budget, deserialize_success_criterion
from src.guardian.goal_snapshot_to_file import (
    CAPABILITY_ID as GOAL_SNAPSHOT_CAPABILITY,
    CAPABILITY_VERSION as GOAL_SNAPSHOT_VERSION,
    GoalSnapshotToFileRequest,
    GoalSnapshotToFileResult,
    GoalSnapshotToFileService,
    normalize_workspace_relative_path,
)
from src.guardian.inbox import expire_inbox_items, repair_inbox_dispositions
from src.utils.clock import get_clock
from src.work_board.authored_packages import (
    capability_spec,
    is_authored,
    is_tool_package,
    stage_package_readiness,
)
from src.workspace import canonical_workspace_root
from src.work_board.communication_contracts import CommunicationPreparationBinding
from src.work_board.contracts import PROCEDURE_LEAF_SCOPE
from src.work_board.repository import (
    BoardAttemptProjection,
    BoardDispatchClaim,
    BoardError,
    BoardRevisionConflict,
    WorkBoardOwner,
    WorkBoardRepository,
    _utc_datetime,
    effective_browser_limits,
)
from src.workflows.job_runtime import (
    DurableJobAdmissionDenied,
    DurableJobError,
    DurableJobIdempotencyConflict,
    DurableJobIdentity,
    DurableJobLeaseError,
    DurableJobSpec,
    DurableJobTransitionError,
    UNCERTAIN_EXTERNAL_EFFECT_STATUSES,
    _job_has_unsafe_effects,
    _terminal_remote_settlement_effect,
    durable_job_repository,
)

logger = logging.getLogger("src.work_board.dispatcher")


def _as_mapping(value: Any) -> Mapping[str, Any]:
    """Return ``value`` when it is a ``Mapping``, else an empty mapping."""
    return value if isinstance(value, Mapping) else {}


def _mapping_field(mapping: Any, key: str) -> Mapping[str, Any]:
    """Return ``mapping[key]`` when both are ``Mapping`` instances, else ``{}``."""
    if not isinstance(mapping, Mapping):
        return {}
    value = mapping.get(key)
    return value if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> list[Any]:
    """Return ``value`` when it is a ``list``, else an empty list."""
    return value if isinstance(value, list) else []


def _dispatcher_module() -> Any | None:
    return sys.modules.get("src.work_board.dispatcher")


def _dispatcher_cls() -> type[Any]:
    mod = _dispatcher_module()
    if mod is not None:
        return cast(type[Any], mod.WorkBoardDispatcher)
    from src.work_board.dispatcher import WorkBoardDispatcher

    return WorkBoardDispatcher


_DEFAULT_RESEARCH_CANCEL_WORKER_WAIT_SECONDS: float = 5


def _resolve_parse_typed_input(task: WorkBoardTask) -> dict[str, Any]:
    mod = _dispatcher_module()
    if mod is not None:
        return cast(dict[str, Any], mod._parse_typed_input(task))
    return _parse_typed_input(task)


async def _resolve_authenticate_session(*args: Any, **kwargs: Any) -> Any:
    mod = _dispatcher_module()
    if mod is not None:
        return await mod.authenticate_session(*args, **kwargs)
    return await authenticate_session(*args, **kwargs)


def _resolve_approval_repository() -> Any:
    mod = _dispatcher_module()
    if mod is not None:
        return mod.approval_repository
    return approval_repository


def _resolve_expire_inbox_items() -> Any:
    mod = _dispatcher_module()
    if mod is not None:
        return mod.expire_inbox_items
    return expire_inbox_items


def _resolve_repair_inbox_dispositions() -> Any:
    mod = _dispatcher_module()
    if mod is not None:
        return mod.repair_inbox_dispositions
    return repair_inbox_dispositions


def _resolve_require_dispatch_active() -> None:
    mod = _dispatcher_module()
    if mod is not None:
        mod.require_dispatch_active()
        return
    from src.work_board.dispatcher import require_dispatch_active

    require_dispatch_active()


def _resolve_goal_snapshot_service() -> Any:
    mod = _dispatcher_module()
    if mod is not None:
        return mod.GoalSnapshotToFileService
    return GoalSnapshotToFileService


def _resolve_research_cancel_wait_seconds() -> float | None:
    mod = _dispatcher_module()
    if mod is not None:
        return cast(float | None, mod._RESEARCH_CANCEL_WORKER_WAIT_SECONDS)
    return _DEFAULT_RESEARCH_CANCEL_WORKER_WAIT_SECONDS


def _resolve_build_repo_repair_executor_compat() -> Any:
    mod = _dispatcher_module()
    if mod is not None:
        return mod._build_repo_repair_executor_compat()
    from src.work_board.dispatcher import _build_repo_repair_executor_compat

    return _build_repo_repair_executor_compat()


DISPATCH_PASS_LIMIT = 20
DISPATCH_ADMISSION_LIMIT = 2
MAX_RUNNING_TASKS = 2
MAX_ATTEMPTS_PER_TASK = 2
DEFAULT_RUNTIME_SECONDS = 300
MAX_RUNTIME_SECONDS = 900
MAX_PARENT_HANDOFF_CONTEXT_BYTES = 32_768
DISPATCHER_PRINCIPAL = "service:work-board"
DISPATCHER_SERVICE = "service:work-board"
DISPATCHER_SESSION = "service-session:work-board"
_SAFE_HANDOFF_ATTEMPT_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,256}$")
_BROWSER_RESULT_PATH = re.compile(
    r"^artifacts/work-board/browser/result-[0-9a-f]{32}\.json$"
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


_GOAL_SNAPSHOT_PREFLIGHT_ERRORS = frozenset(
    {
        "goal_snapshot_criterion_missing",
        "goal_snapshot_verifier_missing",
        "goal_snapshot_evidence_missing",
    }
)


def _preflight_recovery_action(reason_code: str) -> str:
    """Name the operator-owned prerequisite for known goal-verification gates."""

    if reason_code in _GOAL_SNAPSHOT_PREFLIGHT_ERRORS:
        return "configure_goal_success_criterion"
    return "restore_prerequisite"

_TYPED_INPUT_FAILURE_CODES = frozenset(
    {
        "typed_input_missing",
        "typed_input_unavailable",
        "typed_input_unreadable",
        "typed_input_ref_invalid",
        "typed_input_file_invalid",
        "typed_input_path_escape",
        "typed_input_digest_mismatch",
        "typed_input_json_invalid",
        "typed_input_envelope_invalid",
        "typed_input_schema_invalid",
        "typed_input_capability_mismatch",
        "typed_input_goal_binding_mismatch",
        "typed_input_invalid",
        "typed_input_too_large",
        "typed_input_authority_field",
        "typed_input_category_invalid",
        "capability_unregistered",
        "browser_slot_busy",
        "browser_input_invalid",
        "browser_input_artifact_required",
    }
)


@dataclass(frozen=True)
class CapabilitySpec:
    capability_id: str
    version: str
    blocked_reason: str | None = None
    input_category: str = "task"
    # Typed input artifacts are an explicit public-storage boundary.  New
    # capabilities remain ineligible unless their registration opts in after
    # a storage/privacy review; legacy execution continues to use its own
    # workspace references and does not consult this flag.
    secret_like: bool = True



class TypedInputError(ValueError):
    """A task's immutable workspace JSON input failed pre-admission checks."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ProcedureChildBinding:
    """Server-built identity for one native v2 child root.

    This is deliberately a typed, non-public seam.  Calendar root selection
    must never be driven by a caller supplied string or an unchecked mapping;
    the binding is constructed only after the procedure runtime has created
    the canonical child task/attempt/artifact and is revalidated against those
    rows before admission and again before effect/publication.
    """

    parent_job_id: str
    parent_fencing_token: int
    parent_goal_id: str
    parent_goal_revision: int
    parent_owner_principal_id: str
    parent_owner_session_id: str
    parent_plan_digest: str
    parent_template_id: str
    parent_routine_version: int
    parent_board_task_id: str
    parent_board_attempt_id: str
    parent_board_task_revision: int
    parent_board_fencing_token: int
    step_id: str
    child_job_id: str
    child_task: WorkBoardTask
    child_attempt: WorkBoardAttempt
    child_admission_task_revision: int
    child_goal_id: str
    child_goal_revision: int
    child_input_artifact_id: str
    child_input_artifact_digest: str
    child_owner_principal_id: str
    child_owner_session_id: str
    child_capability_id: str
    child_capability_version: str
    input: Mapping[str, Any]

    @classmethod
    def build(
        cls,
        *,
        parent: Mapping[str, Any],
        step: Mapping[str, Any],
        descriptor: Mapping[str, Any],
        child_id: str,
        child_task: WorkBoardTask,
        child_attempt: WorkBoardAttempt,
        input_payload: Mapping[str, Any],
        child_admission_task_revision: int | None = None,
    ) -> "ProcedureChildBinding":
        parent_authority = (
            _as_mapping(parent.get("declared_authority"))
        )
        parent_owner_row = _as_mapping(parent.get("owner"))
        lease = _as_mapping(parent.get("lease"))
        plan = _as_mapping(descriptor.get("plan"))
        plan_digest = _text(descriptor.get("plan_digest")) or _safe_digest(plan)
        parent_id = _text(parent.get("job_id") or parent.get("run_identity"))
        parent_fence = int(lease.get("fencing_token") or 0)
        step_id = _text(step.get("step_id"))
        child_capability = _text(step.get("capability_id"))
        child_version = _text(step.get("capability_version"))
        parent_goal_id = _text(parent.get("goal_id") or parent_authority.get("goal_id"))
        parent_goal_revision = int(parent.get("goal_revision") or parent_authority.get("goal_revision") or 0)
        parent_owner = _text(parent_authority.get("principal")) or _text(parent_owner_row.get("principal_id"))
        parent_session = _text(parent_authority.get("session_id")) or _text(parent.get("operator_session_id") or parent.get("session_id"))
        return cls(
            parent_job_id=parent_id,
            parent_fencing_token=parent_fence,
            parent_goal_id=parent_goal_id,
            parent_goal_revision=parent_goal_revision,
            parent_owner_principal_id=parent_owner,
            parent_owner_session_id=parent_session,
            parent_plan_digest=plan_digest,
            parent_template_id=_text(plan.get("template_id") or parent_authority.get("template_id")),
            parent_routine_version=int(parent.get("routine_version") or parent_authority.get("routine_version") or 0),
            parent_board_task_id=_text(parent_authority.get("board_task_id")),
            parent_board_attempt_id=_text(parent_authority.get("board_attempt_id")),
            parent_board_task_revision=int(parent_authority.get("board_task_revision") or 0),
            parent_board_fencing_token=int(parent_authority.get("board_fencing_token") or 0),
            step_id=step_id,
            child_job_id=_text(child_id),
            child_task=child_task,
            child_attempt=child_attempt,
            child_admission_task_revision=int(child_admission_task_revision or child_task.task_revision),
            child_goal_id=_text(child_task.goal_id),
            child_goal_revision=int(child_task.goal_revision),
            child_input_artifact_id=_text(child_task.input_artifact_id),
            child_input_artifact_digest=_text(child_task.typed_input_digest),
            child_owner_principal_id=_text(child_task.owner_principal_id),
            child_owner_session_id=_text(child_task.owner_session_id),
            child_capability_id=child_capability,
            child_capability_version=child_version,
            input=MappingProxyType(dict(input_payload)),
        )


class _GoalSnapshotInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    file_path: str = Field(min_length=1, max_length=512)

    @field_validator("file_path")
    @classmethod
    def validate_output_path(cls, value: str) -> str:
        from src.tools.filesystem_tool import _is_secret_like_workspace_path

        path = normalize_workspace_relative_path(value)
        if _is_secret_like_workspace_path(path):
            raise ValueError("Snapshot output must not name a secret-like workspace path")
        return path


class _SourceWatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    watch_id: str = Field(min_length=1, max_length=256)
    expected_plan_revision: int = Field(ge=1)


class _RepoChangeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    candidate_id: str = Field(min_length=1, max_length=160)
    repository_path: str = Field(min_length=1, max_length=512)
    patch_artifact_id: str = Field(min_length=1, max_length=160)
    patch_sha256: str = Field(min_length=64, max_length=64)
    allowed_paths: list[str] = Field(min_length=1, max_length=64)
    test_args: list[str] = Field(min_length=1, max_length=16)
    evidence_refs: list[str] = Field(default_factory=list, max_length=32)


class _GitHubInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    dossier_artifact_id: str = Field(min_length=1, max_length=200)
    dossier_sha256: str = Field(min_length=64, max_length=64)
    connection_revision: int = Field(gt=0)
    action: str = Field(min_length=1, max_length=80)
    title: str | None = Field(default=None, max_length=200)
    body: str = Field(min_length=1)
    issue_number: int | None = Field(default=None, gt=0)


class _RoutineInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    routine_id: str = Field(min_length=1, max_length=256)
    version: int = Field(ge=1)
    expected_routine_revision: int = Field(ge=1)
    goal_id: str = Field(min_length=1, max_length=256)
    expected_goal_revision: int = Field(ge=1)
    source_watch_id: str = Field(min_length=1, max_length=256)
    expected_watch_revision: int = Field(ge=1)


class _RoutineV2Input(BaseModel):
    """Strict invocation envelope for a fixed guardian-routine.v2 plan."""

    model_config = ConfigDict(extra="forbid", strict=True)

    routine_id: str = Field(min_length=1, max_length=256)
    version: int = Field(ge=1)
    expected_routine_revision: int = Field(ge=1)
    goal_id: str = Field(min_length=1, max_length=256)
    expected_goal_revision: int = Field(ge=1)
    parameters: dict[str, Any] = Field(default_factory=dict)
    invocation_uuid: str = Field(min_length=1, max_length=256)


from src.integrations.connected_source_contracts import ConnectedSourceTaskInput


class CalendarMeetingPrepInput(ConnectedSourceTaskInput):
    """Strict, provider-identity-free input for one bounded prep task."""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: int = Field(..., ge=1, le=1)
    consent_id: str = Field(min_length=1, max_length=256)
    event_binding_id: str = Field(min_length=1, max_length=256)
    expected_event_binding_revision: int = Field(ge=1)
    expected_consent_revision: int = Field(ge=1)
    expected_connection_revision: int = Field(ge=1)
    event_revision: str = Field(min_length=64, max_length=128)
    calendar_list_revision: str = Field(min_length=64, max_length=128)
    goal_id: str = Field(min_length=1, max_length=256)
    goal_revision: int = Field(ge=1)
    purpose: str = Field(min_length=1, max_length=500)


class CalendarObservationInput(BaseModel):
    """Scheduler-only metadata observation configuration.

    The calendar identity is resolved from the current encrypted consent at
    execution time; it is deliberately not copied into the durable scheduler
    input artifact.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: int = Field(..., ge=1, le=1)
    consent_id: str = Field(min_length=1, max_length=256)
    connection_id: str = Field(min_length=1, max_length=256)
    goal_id: str = Field(min_length=1, max_length=256)
    goal_revision: int = Field(ge=1)
    max_events_per_scan: int = Field(..., ge=1, le=10)


class CalendarRescheduleTime(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    dateTime: str = Field(min_length=1, max_length=128)
    timeZone: str = Field(min_length=1, max_length=128)


class CalendarRescheduleInput(BaseModel):
    """Opaque selection/grant plus literal times; provider IDs stay private."""
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1] = 1
    consent_id: str = Field(min_length=1, max_length=256)
    expected_consent_revision: int = Field(ge=1)
    event_binding_id: str = Field(min_length=1, max_length=256)
    expected_event_binding_revision: int = Field(ge=1)
    goal_id: str = Field(min_length=1, max_length=256)
    goal_revision: int = Field(ge=1)
    new_start: CalendarRescheduleTime
    new_end: CalendarRescheduleTime


class MailWatchInput(BaseModel):
    """Scheduler-only, metadata-only Gmail watch configuration."""

    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1] = 1
    consent_id: str = Field(min_length=1, max_length=256)
    connection_id: str = Field(min_length=1, max_length=256)
    goal_id: str = Field(min_length=1, max_length=256)
    goal_revision: int = Field(ge=1)
    source_consent_revision: int = Field(ge=1)
    label_ids: list[str] = Field(min_length=1, max_length=3)
    window_days: Literal[7] = 7
    max_messages: int = Field(..., ge=1, le=10)


class MailReplyDraftInput(ConnectedSourceTaskInput):
    """Server-produced, body-free input for one reviewed Mail reply draft."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    schema_version: Literal[1] = 1
    connection_id: str = Field(min_length=1, max_length=256)
    expected_connection_revision: int = Field(ge=1)
    message_binding_id: str = Field(min_length=1, max_length=256)
    expected_message_revision: str = Field(min_length=8, max_length=128)
    mail_consent_id: str = Field(min_length=1, max_length=256)
    expected_source_consent_revision: int = Field(ge=1)
    expected_model_consent_revision: int = Field(ge=1)
    goal_id: str = Field(min_length=1, max_length=256)
    expected_goal_revision: int = Field(ge=1)
    reply_intent: str = Field(min_length=1, max_length=2000)
    style: Literal["brief", "formal"]


_TYPED_INPUT_MODELS: dict[str, type[BaseModel]] = {
    GOAL_SNAPSHOT_CAPABILITY: _GoalSnapshotInput,
    "guardian.research-watch.v1": _SourceWatchInput,
    "engineering.repo-change.v1": _RepoChangeInput,
    "work.github-followthrough.v1": _GitHubInput,
    "guardian-routine.v1": _RoutineInput,
    "guardian-routine.v2": _RoutineV2Input,
    "calendar.meeting-prep.v1": CalendarMeetingPrepInput,
    "calendar.observe_due_events.v1": CalendarObservationInput,
    "calendar.event.reschedule.v1": CalendarRescheduleInput,
    "gmail.scan_metadata.v1": MailWatchInput,
    "work.mail-reply-draft.v1": MailReplyDraftInput,
}


_AUTHORITY_INPUT_KEYS = frozenset(
    {
        "owner",
        "owner_id",
        "owner_principal_id",
        "owner_session_id",
        "session_id",
        "operator_session_id",
        "approval",
        "approval_id",
        "budget",
        "budget_microusd",
        "executor",
        "executor_id",
        "priority",
        "grant",
        "grant_id",
        "authority",
        "authority_digest",
        "lease",
        "lease_id",
        "fence",
        "fencing_token",
        "task_id",
        "attempt_id",
        "input_artifact_id",
        "artifact_id",
        "expires_at",
    }
)


def _reject_authority_input_keys(value: Any, *, path: str = "input", allow_connected_citations: bool = False) -> None:
    """Reject server-owned authority fields at every input nesting level."""

    if isinstance(value, Mapping):
        for key, child in value.items():
            normalized = str(key).strip().casefold().replace("-", "_")
            citation_expiry = allow_connected_citations and normalized == "expires_at" and re.fullmatch(r"input\.connected_sources\[[0-2]\]\.item_refs\[[0-9]\]", path) is not None
            if normalized in _AUTHORITY_INPUT_KEYS and not citation_expiry:
                raise TypedInputError(
                    "typed_input_authority_field",
                    f"{path} contains a server-owned authority field",
                )
            _reject_authority_input_keys(child, path=f"{path}.{normalized[:64]}", allow_connected_citations=allow_connected_citations)
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value[:64]):
            _reject_authority_input_keys(child, path=f"{path}[{index}]", allow_connected_citations=allow_connected_citations)


def _typed_input_model(capability_id: str) -> type[BaseModel] | None:
    if capability_id == "agent.task.v1":
        from src.work_board.contracts import GeneralTaskEnvelope
        return GeneralTaskEnvelope
    if capability_id == "inference.near-text.v1":
        from src.model_fabric.near_text_contracts import NearTextInput
        return NearTextInput
    if capability_id == "work.context.selected_text.v1":
        from src.workflows.selected_context_contract import Metadata
        return Metadata
    from src.work_board.authored_packages import is_authored
    if is_authored(capability_id):
        from src.work_board.tool_package_contracts import AuthoredJsonInput
        return AuthoredJsonInput
    if capability_id == "work.document-compare.v1":
        from src.work_board.document_compare_contracts import DocumentCompareInput
        return DocumentCompareInput
    if is_tool_package(capability_id):
        from src.work_board.tool_package_contracts import JsonFormatInput
        return JsonFormatInput
    if capability_id == "work.research-dossier.v1":
        from src.work_board.research_contracts import ResearchDossierInput
        return ResearchDossierInput
    if capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
        from src.work_board.pipeline_contracts import EvidenceConsumerInput
        return EvidenceConsumerInput
    if capability_id == "memory.opportunity-preference.v1":
        from src.guardian.opportunity_preferences import OpportunityPreferenceInput
        return OpportunityPreferenceInput
    model_type = _TYPED_INPUT_MODELS.get(capability_id)
    if model_type is not None:
        return model_type
    if capability_id == "browser.public-task.v1":
        # Keep the runner as the owner of the strict browser grammar while
        # avoiding an import cycle during normal dispatcher startup.
        try:
            from src.browser.task_runner import BrowserTaskInput
        except (ImportError, ModuleNotFoundError):
            return None
        return BrowserTaskInput
    if capability_id == "engineering.repo-repair.v1":
        # The repair workflow owns its strict intent model.  Resolve it lazily
        # so the workflow module can import the board contracts without a
        # dispatcher import cycle during application startup.
        try:
            from src.workflows.repo_repair import RepoRepairCapabilityInput
        except (ImportError, ModuleNotFoundError):
            return None
        return RepoRepairCapabilityInput
    return None


REGISTERED_CAPABILITIES: dict[str, CapabilitySpec] = {
    "agent.task.v1": CapabilitySpec("agent.task.v1", "1", secret_like=False),
    "inference.near-text.v1": CapabilitySpec("inference.near-text.v1", "1", secret_like=False),
    "memory.opportunity-preference.v1": CapabilitySpec("memory.opportunity-preference.v1", "1", secret_like=False),
    "work.context.selected_text.v1": CapabilitySpec(
        "work.context.selected_text.v1", "browser-selected-text-v1",
        blocked_reason="selected_context_exact_operator_control_required",
        input_category="operator", secret_like=False),
    "work.document-compare.v1": CapabilitySpec("work.document-compare.v1", "1", secret_like=False),
    "work.json-format.v1": CapabilitySpec("work.json-format.v1", "1", secret_like=False),
    "work.research-dossier.v1": CapabilitySpec("work.research-dossier.v1", "1", secret_like=False),
    "work.evidence-dossier.v1": CapabilitySpec("work.evidence-dossier.v1", "1", secret_like=False),
    "work.local-evidence-report.v1": CapabilitySpec("work.local-evidence-report.v1", "1", secret_like=False),
    GOAL_SNAPSHOT_CAPABILITY: CapabilitySpec(
        GOAL_SNAPSHOT_CAPABILITY,
        GOAL_SNAPSHOT_VERSION,
        secret_like=False,
    ),
    "guardian.research-watch.v1": CapabilitySpec(
        "guardian.research-watch.v1",
        "1",
        secret_like=False,
    ),
    "engineering.repo-change.v1": CapabilitySpec(
        "engineering.repo-change.v1",
        "1",
    ),
    "engineering.repo-repair.v1": CapabilitySpec(
        "engineering.repo-repair.v1",
        "1",
        input_category="task",
        secret_like=False,
    ),
    "work.github-followthrough.v1": CapabilitySpec(
        "work.github-followthrough.v1",
        "1",
    ),
    "guardian-routine.v1": CapabilitySpec(
        "guardian-routine.v1",
        "1",
    ),
    "guardian-routine.v2": CapabilitySpec(
        "guardian-routine.v2",
        "guardian-routine.v2",
        input_category="task",
        secret_like=False,
    ),
    "browser.public-task.v1": CapabilitySpec(
        "browser.public-task.v1",
        "1",
        input_category="task",
        secret_like=False,
    ),
    "calendar.meeting-prep.v1": CapabilitySpec(
        "calendar.meeting-prep.v1",
        "1",
        input_category="task",
        secret_like=False,
    ),
    "calendar.observe_due_events.v1": CapabilitySpec(
        "calendar.observe_due_events.v1",
        "1",
        input_category="scheduler",
        secret_like=False,
    ),
    "calendar.event.reschedule.v1": CapabilitySpec(
        "calendar.event.reschedule.v1", "calendar-exact-reschedule-v1",
        blocked_reason="calendar_exact_operator_control_required",
        input_category="task", secret_like=False,
    ),
    "gmail.scan_metadata.v1": CapabilitySpec(
        "gmail.scan_metadata.v1",
        "1",
        input_category="scheduler",
        secret_like=False,
    ),
    "work.mail-reply-draft.v1": CapabilitySpec(
        "work.mail-reply-draft.v1",
        "1",
        input_category="task",
        # The input is deliberately limited to local binding/revision
        # references and operator intent.  It never contains provider IDs or
        # message body; the private source/draft artifacts remain encrypted
        # and are not exposed through generic board projections.
        secret_like=False,
    ),
}


def validate_capability_input(
    capability_id: str,
    raw: Mapping[str, Any],
    *,
    allow_scheduler: bool = False,
    general_task_publication=None,
) -> dict[str, Any]:
    """Validate and canonicalize one registered capability input.

    This provider-free bridge is shared by typed-input artifact creation and
    execution-time parsing.  It intentionally returns only the strict model
    dump; owner/session/approval/budget/executor authority stays server-side.
    """

    normalized_capability = _text(capability_id)
    from src.work_board.authored_packages import capability_spec, is_authored, staged_registration
    spec = capability_spec(normalized_capability)
    if spec is None:
        raise TypedInputError("capability_unregistered", "the task names no registered capability")
    if spec.input_category != "task" and not (allow_scheduler and spec.input_category == "scheduler"):
        raise TypedInputError("typed_input_category_invalid", "the capability is not executable as a task")
    if not isinstance(raw, Mapping):
        raise TypedInputError("typed_input_invalid", "typed input must be an object")
    scan = raw
    if normalized_capability == "agent.task.v1" and general_task_publication is None and any(
        key in raw for key in ("proposal_group", "proposal_provenance")):
        raise TypedInputError("typed_input_authority_field", "Proposal provenance is server-owned")
    if general_task_publication is not None:
        if normalized_capability != "agent.task.v1":
            raise TypedInputError("typed_input_authority_field", "Task provenance cannot bind another capability")
        from src.work_board.general_task_proposal import publication_scan_input
        scan = publication_scan_input(general_task_publication, raw)
    _reject_authority_input_keys(scan, allow_connected_citations=normalized_capability in {"work.mail-reply-draft.v1", "calendar.meeting-prep.v1"})
    model_type = _typed_input_model(normalized_capability)
    if model_type is None:
        raise TypedInputError("capability_unregistered", "the capability input model is unavailable")
    try:
        validated = model_type.model_validate(dict(raw))
    except ValidationError as exc:
        raise TypedInputError("typed_input_invalid", "typed input does not match the capability schema") from exc
    if is_authored(normalized_capability):
        staged_registration(normalized_capability).adapter.input(cast(Any, validated).json_text.encode("utf-8"))
    return validated.model_dump(mode="json", exclude_none=True)


def registered_executor_id(capability_id: str) -> str | None:
    """Return the server-owned work-board lane for a registered capability.

    Capability registration is the authority for the lane.  Callers and model
    proposals may carry an executor value as a compatibility hint, but the
    dispatcher, repository, and triage paths must all compare against this
    derived value before admitting executable work.
    """

    if is_authored(_text(capability_id)):
        # Pure namespace projection only. Exact registration is staged by
        # input/task/readiness and native authority fences, never by this
        # lane-string comparison inside a canonical writer.
        return f"seraph-work-board:{_text(capability_id)}"
    from src.work_board.authored_packages import capability_spec
    capability = capability_spec(_text(capability_id))
    if capability is None:
        return None
    return f"seraph-work-board:{capability.capability_id}"


def _now() -> datetime:
    return get_clock().now(timezone.utc)


def _safe_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _text(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip()


def _load_json_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return dict(decoded) if isinstance(decoded, Mapping) else {}


def _board_attempt_uuid(attempt_id: str, task_id: str) -> uuid.UUID:
    """Normalize the durable attempt identity for adapter-specific IDs."""

    try:
        return uuid.UUID(str(attempt_id))
    except (ValueError, AttributeError, TypeError):
        return uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"seraph:work-board-attempt:{task_id}:{attempt_id}",
        )


def _status(value: Any) -> str:
    if isinstance(value, Mapping):
        receipt = value.get("receipt")
        receipt_status = receipt.get("status") if isinstance(receipt, Mapping) else None
        return _text(value.get("status") or receipt_status)
    return _text(value)


def _repair_approval_resume_recovery_ready(projection: Mapping[str, Any]) -> bool:
    """Recognize the exact post-approval repair recovery ledger.

    A repair root can be queued after approval while retaining the successful
    remote model-admission effect that produced its proposal.  The approval
    transition appends one server-validated ``approval_resume`` record to that
    ledger.  Resume is safe only for that exact two-part shape: one consumed
    approval record and one settled canonical remote admission bound to this
    job and owner.  Unknown effect kinds, duplicate approval records, foreign
    bindings, and unresolved/cost-liable admissions remain ineligible.
    """

    effects = projection.get("effects")
    if not isinstance(effects, list) or len(effects) < 2:
        return False
    job_id = _text(projection.get("job_id") or projection.get("run_identity"))
    owner = _as_mapping(projection.get("owner"))
    owner_principal_id = _text(owner.get("principal_id"))
    if not job_id or not owner_principal_id:
        return False

    authority = (
        _as_mapping(projection.get("declared_authority"))
    )
    approval_id = _text(authority.get("approval_id"))
    if not approval_id and isinstance(authority.get("approval"), Mapping):
        approval_id = _text(
            authority["approval"].get("approval_id") or authority["approval"].get("id")
        )
    authority_digest = _text(projection.get("authority_digest"))
    if not approval_id or not authority_digest:
        return False

    approval_receipts: list[Mapping[str, Any]] = []
    remote_effects: list[Mapping[str, Any]] = []
    for effect in effects:
        if not isinstance(effect, Mapping):
            return False
        kind = _text(effect.get("kind"))
        effect_type = _text(effect.get("effect_type"))
        if kind == "approval_resume":
            # Approval transitions append their own typed record; accepting a
            # generic effect with the same status would bypass that boundary.
            if effect_type or _text(effect.get("receipt_kind")):
                return False
            approval_receipts.append(effect)
            continue
        if effect_type != "remote_inference_admission" or kind:
            return False
        if _text(effect.get("receipt_kind")) != "effect":
            return False
        if (
            _terminal_remote_settlement_effect(
                [effect],
                expected_job_id=job_id,
                expected_owner_id=owner_principal_id,
            )
            is None
        ):
            return False
        remote_effects.append(effect)

    # The model proposal has one durable broker admission and the approval
    # transition has one durable resume record.  Repeated records are not a
    # harmless history variant: they indicate a malformed or replayed ledger.
    if len(approval_receipts) != 1 or len(remote_effects) != 1:
        return False
    approval = approval_receipts[0]
    if (
        _text(approval.get("status")) != "approved"
        or _text(approval.get("approval_request_status")) != "consumed"
        or _text(approval.get("approval_id")) != approval_id
        or _text(approval.get("authority_digest")) != authority_digest
    ):
        return False

    expected_owner_kind = _text(owner.get("kind"))
    expected_service_id = _text(owner.get("service_id"))
    if (
        not expected_owner_kind
        or not _text(approval.get("operator_principal_id"))
        or _text(approval.get("owner_kind")) != expected_owner_kind
        or _text(approval.get("owner_principal_id")) != owner_principal_id
        or _text(approval.get("service_id")) != expected_service_id
    ):
        return False
    expected_operator_session_id = _text(
        projection.get("operator_session_id") or projection.get("session_id")
    )
    if expected_operator_session_id and _text(approval.get("operator_session_id")) != expected_operator_session_id:
        return False

    for field_name in (
        "goal_id",
        "goal_revision",
        "plan_revision",
        "capability_version",
        "budget_digest",
    ):
        expected = projection.get(field_name)
        actual = approval.get(field_name)
        if expected is None:
            if actual not in (None, ""):
                return False
        elif actual != expected:
            return False

    raw_expires_at = approval.get("expires_at")
    if raw_expires_at is None:
        return False
    try:
        expires_at = float(raw_expires_at)
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(expires_at) or expires_at <= _now().timestamp():
        return False
    return True


def _browser_cleanup_receipt_proven(projection: Mapping[str, Any]) -> bool:
    """Require the canonical typed cleanup effect before board success."""

    effects = projection.get("effects")
    if not isinstance(effects, list):
        return False
    for effect in reversed(effects[-100:]):
        if not isinstance(effect, Mapping):
            continue
        if effect.get("receipt_kind") != "effect" or effect.get("effect_type") != "browser_context_cleanup":
            continue
        details = effect.get("details")
        if not isinstance(details, Mapping) or effect.get("status") != "succeeded":
            return False
        cleanup_status = details.get("cleanup_status")
        if cleanup_status == "cleanup_verified":
            return details.get("memory_status") == "no_learning"
        if cleanup_status == "not_needed":
            return details.get("context_not_started") is True and details.get("memory_status") == "no_learning"
        return False
    return False


def _browser_verified_artifact_reference(
    projection: Mapping[str, Any],
    *,
    job_id: str,
    file_path: str,
    content_sha256: str,
    readback_id: str,
) -> dict[str, Any] | None:
    """Join the canonical artifact and readback receipts for board output.

    The runner returns a path as its execution receipt, while the Work Board
    inspector requires the opaque artifact identity recorded by the durable
    repository.  Only a same-job, same-path, same-digest verified pair may be
    projected as an inspectable artifact reference.
    """

    if (
        not _BROWSER_RESULT_PATH.fullmatch(file_path)
        or not _SHA256.fullmatch(content_sha256)
        or not _text(readback_id)
    ):
        return None
    from src.browser.task_runner import browser_artifact_path_for_job

    if browser_artifact_path_for_job(job_id) != file_path:
        return None
    artifacts = projection.get("artifacts")
    if not isinstance(artifacts, list):
        return None
    artifact: Mapping[str, Any] | None = None
    for item in reversed(artifacts[-100:]):
        if not isinstance(item, Mapping):
            continue
        if (
            item.get("artifact_type") != "browser_public_task_result"
            or item.get("producer") != "browser_public_task"
            or item.get("file_path") != file_path
            or item.get("content_sha256") != content_sha256
            or item.get("exists") is not True
            or item.get("job_id") not in (None, "", job_id)
        ):
            continue
        expected_id = artifact_id_for(
            file_path=file_path,
            artifact_type="browser_public_task_result",
            producer="browser_public_task",
            run_id=job_id,
            content_sha256=content_sha256,
        )
        if item.get("artifact_id") == expected_id:
            artifact = item
            break
    if artifact is None:
        return None

    effects = projection.get("effects")
    if not isinstance(effects, list):
        return None
    verified_at: str | None = None
    for item in reversed(effects[-100:]):
        if not isinstance(item, Mapping):
            continue
        details = item.get("details")
        if (
            item.get("receipt_kind") != "readback"
            or item.get("effect_type") != "browser_public_task_result"
            or item.get("status") not in {"succeeded", "read_back", "reconciled"}
            or item.get("target_path") != file_path
            or item.get("target_digest") != content_sha256
            or item.get("content_sha256") != content_sha256
            or item.get("readback_id") != readback_id
            or item.get("job_id") not in (None, "", job_id)
            or not isinstance(details, Mapping)
            or details.get("verified") is not True
        ):
            continue
        raw_verified_at = _text(item.get("verified_at"))
        if raw_verified_at:
            try:
                parsed = datetime.fromisoformat(raw_verified_at.replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
            if parsed.tzinfo is None or len(raw_verified_at) > 64:
                continue
            verified_at = raw_verified_at
        break
    else:
        return None

    reference = {
        "artifact_id": artifact["artifact_id"],
        "file_path": file_path,
        "content_sha256": content_sha256,
        "workflow_run_id": job_id,
        "readback_id": readback_id,
        "verified": True,
    }
    if verified_at is not None:
        reference["verified_at"] = verified_at
    return reference


# The refused root keeps its underlying code here, so a recovery pass can still show the exact fix (#1144).
_REFUSED_DRAFT_SUMMARY = "Board draft runtime refused before any external effect: "


def _refused_draft_detail(projection: Mapping[str, Any]) -> str:
    result = projection.get("result")
    summary = _text(result.get("summary")) if isinstance(result, Mapping) else ""
    return summary.removeprefix(_REFUSED_DRAFT_SUMMARY)[:128] if summary.startswith(_REFUSED_DRAFT_SUMMARY) else ""


def _safe_error_code(exc: BaseException) -> str:
    code = _text(getattr(exc, "code", None))
    if code and len(code) <= 128 and all(char.isalnum() or char in {"_", "-", ":", "."} for char in code):
        return code
    return type(exc).__name__[:128] or "adapter_blocked"


# #1367/#1385: the WorkBoard capabilities that read Google, and the capability
# seam that admits each one's durable job.
_GOOGLE_SOURCE_SEAMS = {
    "work.mail-reply-draft.v1": "src.runtime_plugins.mail_seam",
    "calendar.meeting-prep.v1": "src.runtime_plugins.calendar_seam",
}


def _google_source_seam(capability_id: str):
    """The mail or calendar seam module that admits this capability's Google read, or None."""
    module = _GOOGLE_SOURCE_SEAMS.get(capability_id)
    if module is None:
        return None
    import importlib
    return importlib.import_module(module)


def _google_source_admission(capability_id: str, communication_binding):
    """``admit_job``'s ``admission_authority_check`` for a Google-reading board job (#1367, #1385).

    The seam's own ``admission_check`` runs as the guard's last step inside the
    insert transaction. A communications source keeps its sealed preparation
    guard and runs the seam check after its reservation write, so a refusal
    rolls both back.
    """
    from src.work_board.communication_preparation import preparation_admission
    check = _google_source_seam(capability_id).admission_check
    if communication_binding is not None:
        return preparation_admission(communication_binding, capability_check=check)
    return check


def _google_seam_refusal_code(exc: BaseException) -> str | None:
    """The stable code of a mail or calendar seam refusal raised inside a job admission."""
    code = getattr(exc, "code", None)
    return code if code in {"mail_capability_unavailable", "calendar_capability_unavailable"} else None


_STABLE_REASON_CODES = frozenset(
    {
        "adapter_blocked",
        "board_worker_runtime_unavailable",
        "board_worker_settlement_refused",
        "browser_input_invalid",
        "browser_policy_blocked",
        "browser_runtime_unavailable",
        "browser_capability_unavailable",
        "sandbox_capability_unavailable",
        "repository_capability_unavailable",
        "github_capability_unavailable",
        "mail_capability_unavailable",
        "calendar_capability_unavailable",
        "browser_slot_busy",
        "browser_lane_unavailable",
        "browser_unknown_effect",
        "admission_or_execution_blocked",
        "admission_binding_missing",
        "cancelled",
        "capability",
        "cleanup_unproven",
        "connection_revision_stale",
        "mail_connection_revision_stale",
        "mail_consent_revision_stale",
        "mail_consent_unavailable",
        "mail_message_not_found",
        "mail_message_scope_stale",
        "mail_model_consent_required",
        "mail_reply_authority_stale",
        "mail_reply_output_invalid",
        "mail_reply_source_drift",
        "cost_liability",
        "dependency_unfinished",
        "dispatcher_failure",
        "execution_blocked",
        # A NEAR answer that was paid for and not used; the Board has text for each.
        "near_tee_output_truncated", "near_tee_model_mismatch", "near_tee_empty_output", "near_tee_answer_invalid",
        "near_answer_unavailable",
        "near_owner_outstanding_limit",
        "executor_missing",
        "executor_lane_mismatch",
        "executor_requires_capability",
        "extract_selector_timeout",
        "goal_binding_stale",
        "goal_not_admitted",
        "goal_not_active",
        "goal_not_found",
        "goal_owner_unbound",
        "goal_revision_stale",
        "goal_snapshot_executed_and_verified",
        "needs_input",
        "no_external_effect",
        "not_dispatched",
        "operator_cancelled",
        "operator_retry",
        "owner_mismatch",
        "owner_session_invalid",
        "package_review_required",
        "pending_admission",
        "reconcile_admission_binding",
        "reconcile_external_effect",
        "repo_isolation_unavailable",
        "restore_prerequisite",
        "routine_not_active",
        "routine_revision_stale",
        "routine_version_binding_invalid",
        "routine_version_not_installed",
        "scheduled_not_due",
        "session_expired",
        "session_revoked",
        "transient",
        "typed_input_goal_binding_mismatch",
        "typed_input_invalid",
        "typed_input_missing",
        "typed_input_unavailable",
        "typed_input_unreadable",
        "unknown_effect",
        "verified_readback_missing",
        "watch_not_active",
        "watch_plan_revision_stale",
    }
)


# Capabilities whose execution needs one model step on a canonical route
# (ADR-035 inactive-route preflight). General tasks are checked by their
# planner; their accepted native execution makes no model call.
_CAPABILITY_MODEL_ROUTES = {
    # #1111: the drafts read external content (a Gmail message, a Calendar
    # event) and run on their own routes, no longer on strategist_agent.
    "work.mail-reply-draft.v1": "mail_reply_draft",
    "calendar.meeting-prep.v1": "meeting_prep",
    "work.research-dossier.v1": "readonly_research_child",
}


# Drafts that read a source and write a local result; they change nothing outside Seraph.
_BOARD_DRAFT_CAPABILITIES = frozenset({"work.mail-reply-draft.v1", "calendar.meeting-prep.v1"})


def holds_goal_slot(task: WorkBoardTask, attempt: WorkBoardAttempt | None) -> bool:
    """A blocked card whose ended run still counts against its Goal's outstanding limit.

    A draft runtime refusal already closed its procedure run (#1144), and a step or a
    communication source is bounded by its parent instead of holding a slot.
    """
    from src.runtime_plugins.board_worker_turns import BOARD_WORKER_REFUSALS
    procedure = _text(task.capability_id) == "guardian-routine.v2"
    return bool(
        (procedure or _text(task.capability_id) in _BOARD_DRAFT_CAPABILITIES)
        and task.idempotency_scope not in {"communication-source", PROCEDURE_LEAF_SCOPE}
        and not (procedure and task.block_reason in BOARD_WORKER_REFUSALS)
        # A card can say unknown_effect with nothing unresolved; the run's own ledger decides.
        and task.block_kind in {"capability", "transient", "unknown_effect"}
        and attempt is not None and attempt.workflow_run_id and attempt.ended_at is not None
    )


# The model answer was settled (NEAR billing, or zero on the operator's own
# server) and not used.
_NOT_ADOPTED_SUMMARY = "Model answer not adopted; its request was settled"


def _near_known_cost_failure(exc: BaseException) -> str | None:
    """The slot code of a settled provider failure in ``exc``'s chain.

    A NEAR TEE known-cost failure (settled from NEAR billing) or an
    own-server failure (ADR-040, settled at zero cost). Precontact denials
    are not settled failures and keep their own handling.
    """
    from src.model_fabric.near_tee import NearTeeError
    from src.model_fabric.near_tee_vertical import near_tee_failure_code
    from src.model_fabric.own_server_endpoint import OwnServerError
    seen = 0
    current: BaseException | None = exc
    while current is not None and seen < 4:
        if isinstance(current, (NearTeeError, OwnServerError)):
            return near_tee_failure_code(current)
        current = current.__cause__ or current.__context__
        seen += 1
    return None


def _route_provider(context: Any) -> str:
    """The provider class of a governed Mail/Calendar context (#1159)."""
    from src.model_fabric.near_tee_vertical import context_provider_kind
    return context_provider_kind(context)


# The one model call of a Mail reply draft and a meeting brief. It is checked against the
# reviewed worker preset before any contact, and the same values build the call (#1144).
# The call sites spell the route out: the inference inventory test pins it there.

_BOARD_DRAFT_ROUTES = {"worker.mail_reply_draft": "mail_reply_draft", "worker.meeting_prep": "meeting_prep"}


def _draft_output_tokens(runtime_path: str, requested: int) -> int:
    """The output bound a Mail/Calendar request declares (#1159).

    On NEAR TEE it never exceeds the text slot's reviewed output bound, so the
    route's capability check admits it; the transport clamps to the same bound.
    """
    from src.model_fabric.near_tee_vertical import near_tee_vertical_route
    route = near_tee_vertical_route(runtime_path)
    return min(int(requested), route.max_output_tokens) if route is not None else int(requested)


def _draft_model_route_ready(policy: Any) -> bool:
    """Mail/Calendar: the governed draft route (#1111) without fallback.

    #1159: the NEAR TEE text slot (its sole provider kind) or, in the explicit
    legacy test mode only, the retained OpenRouter route.
    """
    from src.model_fabric.retirement import openrouter_retired
    provider_kinds = set(getattr(policy, "allowed_provider_kinds", ()) or ())
    # ADR-040: the text slot may be on the operator's own server instead.
    allowed = (({"near_tee"}, {"own_server"}) if openrouter_retired()
        else ({"near_tee"}, {"own_server"}, {"openrouter"}))
    # ADR-037 (#1284): availability never depends on a cost ceiling.
    return not bool(getattr(policy, "fallback_allowed", False)) and provider_kinds in allowed


def _capability_route_block(capability: str, model_route: str) -> str | None:
    """#1159: every model-backed board capability runs on the NEAR TEE text
    slot; the shared route-block precedence names why it cannot (no contact)."""
    from src.model_fabric.near_tee_vertical import vertical_route_block
    return vertical_route_block(model_route)


def _stable_reason_code(value: Any, *, fallback: str = "execution_blocked") -> str:
    """Map adapter/runtime failures to a closed, non-sensitive code set."""

    candidate = _text(value).lower()
    if candidate in _STABLE_REASON_CODES:
        return candidate
    from src.model_fabric.retirement import ROUTE_BLOCK_REASONS
    if candidate in ROUTE_BLOCK_REASONS:
        # ADR-035 route blocks are stable operator-visible codes (#1159).
        return candidate
    if any(token in candidate for token in ("unknown", "effect", "cost", "reconcile")):
        return "unknown_effect"
    if any(token in candidate for token in ("approval", "input", "consent", "review")):
        return "needs_input"
    if any(
        token in candidate
        for token in (
            "credential",
            "connection",
            "grant",
            "authority",
            "capability",
            "isolation",
            "profile",
            "route",
            "budget",
            "provider",
            "config",
            "permission",
        )
    ):
        return "capability"
    if any(token in candidate for token in ("timeout", "timed", "rate", "retry", "failed", "failure", "deadline")):
        return "transient"
    return fallback if fallback in _STABLE_REASON_CODES else "execution_blocked"


def _github_approval_block_projection(
    approval_outcome: Mapping[str, Any],
    *,
    job_id: str,
) -> dict[str, Any]:
    """Build a safe board block receipt without losing the raw recovery class."""

    raw_reason = _text(approval_outcome.get("reason_code")) or "approval_not_current"
    if approval_outcome.get("retry_safe_after_terminal_cancel") is True:
        reason = _text(approval_outcome.get("reason_code"))
        return {
            "outcome": f"{reason}_no_effect"[:128],
            "block_kind": "cancelled",
            "block_reason": f"{reason}_no_effect"[:256],
            "result_refs": [
                {
                    "job_id": job_id,
                    "workflow_run_id": job_id,
                    "status": "cancelled",
                    "reason_code": "no_external_effect",
                    "recovery_action": "retry",
                }
            ],
        }

    reason_code = _stable_reason_code(raw_reason)
    recovery_action = _text(approval_outcome.get("recovery_action")) or "retry_after_prerequisite"
    if recovery_action == "reconcile_admission_binding":
        block_kind = "reconcile_admission_binding"
    elif raw_reason in {"approval_not_current", "approval_expired", "approval_denied"} or reason_code == "needs_input":
        block_kind = "needs_input"
    else:
        block_kind = "capability"
    return {
        "outcome": reason_code,
        "block_kind": block_kind,
        "block_reason": reason_code,
        "result_refs": [
            {
                "job_id": job_id,
                "workflow_run_id": job_id,
                "status": "blocked",
                "reason_code": reason_code,
                "recovery_action": recovery_action,
            }
        ],
    }


def _parse_typed_input(task: WorkBoardTask) -> dict[str, Any]:
    """Load and strictly validate one immutable workspace JSON envelope.

    The board stores only the reference and digest.  All execution authority,
    owner/session/goal binding, budget, deadline, and approval state come from
    the live task and canonical runtime, so none of those fields are accepted
    from the input file.
    """

    reference = _text(task.typed_input_ref)
    if not reference.startswith("workspace-json:"):
        raise TypedInputError(
            "typed_input_ref_invalid",
            "typed_input_ref must use workspace-json:<relative .json path>",
        )
    relative = reference[len("workspace-json:") :].strip()
    try:
        relative = normalize_workspace_relative_path(relative)
    except (TypeError, ValueError) as exc:
        raise TypedInputError("typed_input_ref_invalid", str(exc)) from exc
    if not relative.lower().endswith(".json"):
        raise TypedInputError("typed_input_file_invalid", "typed input must reference a .json file")
    try:
        root = Path(canonical_workspace_root(settings.workspace_dir)).resolve(strict=True)
    except Exception as exc:
        # Workspace lifecycle operations may remove or replace the root between
        # readiness and admission.  Do not leak FileNotFoundError or a
        # workspace-specific exception through the dispatcher; all resolution
        # failures are typed pre-admission capability failures.
        raise TypedInputError(
            "typed_input_unavailable",
            "the canonical workspace root is unavailable",
        ) from exc
    candidate = root / relative
    try:
        resolved = candidate.resolve(strict=True)
    except Exception as exc:
        raise TypedInputError("typed_input_missing", "typed input file is unavailable") from exc
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise TypedInputError("typed_input_path_escape", "typed input escapes the canonical workspace") from exc
    if not resolved.is_file() or resolved.is_symlink():
        raise TypedInputError("typed_input_file_invalid", "typed input must be a regular file")
    try:
        payload = resolved.read_bytes()
    except OSError as exc:
        raise TypedInputError("typed_input_unreadable", "typed input cannot be read") from exc
    if len(payload) > 64 * 1024:
        raise TypedInputError("typed_input_too_large", "typed input exceeds 64 KiB")
    expected_digest = _text(task.typed_input_digest).lower()
    actual_digest = hashlib.sha256(payload).hexdigest()
    if not expected_digest or actual_digest != expected_digest:
        raise TypedInputError("typed_input_digest_mismatch", "typed input digest does not match the task")
    try:
        envelope = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TypedInputError("typed_input_json_invalid", "typed input is not valid UTF-8 JSON") from exc
    if not isinstance(envelope, Mapping):
        raise TypedInputError("typed_input_envelope_invalid", "typed input envelope must be an object")
    if set(envelope) != {"schema_version", "capability_id", "input"}:
        raise TypedInputError("typed_input_envelope_invalid", "typed input envelope has unexpected fields")
    if envelope.get("schema_version") != 1:
        raise TypedInputError("typed_input_schema_invalid", "typed input schema_version must be 1")
    capability_id = _text(task.capability_id)
    if envelope.get("capability_id") != capability_id:
        raise TypedInputError("typed_input_capability_mismatch", "typed input capability does not match the task")
    raw_input = envelope.get("input")
    if not isinstance(raw_input, Mapping):
        raise TypedInputError("typed_input_invalid", "typed input must contain an object input")
    try:
        if capability_id == "agent.task.v1" and _text(task.input_artifact_id):
            from src.work_board.general_task_proposal import stored_scan_input
            _reject_authority_input_keys(stored_scan_input(task, raw_input))
        else:
            _reject_authority_input_keys(raw_input, allow_connected_citations=capability_id in {"work.mail-reply-draft.v1", "calendar.meeting-prep.v1"})
    except TypedInputError as exc:
        # Preserve the legacy workspace-envelope contract.  Older callers and
        # their operator receipts intentionally expose one generic invalid
        # input reason; the typed-artifact creation seam calls
        # ``validate_capability_input`` directly and may retain the more
        # specific authority-field code.
        raise TypedInputError("typed_input_invalid", str(exc)) from exc
    model_type = _typed_input_model(capability_id)
    if model_type is None:
        raise TypedInputError("capability_unregistered", "the task names no registered capability")
    try:
        validated = model_type.model_validate(dict(raw_input))
    except ValidationError as exc:
        raise TypedInputError("typed_input_invalid", "typed input does not match the capability schema") from exc
    result = validated.model_dump(mode="json", exclude_none=True)
    if capability_id in {"guardian-routine.v1", "guardian-routine.v2"}:
        if (
            result.get("goal_id") != _text(getattr(task, "goal_id", ""))
            or int(result.get("expected_goal_revision", 0))
            != int(getattr(task, "goal_revision", 0) or 0)
        ):
            raise TypedInputError(
                "typed_input_goal_binding_mismatch",
                "routine typed input goal binding does not match the canonical task",
            )
    if capability_id == "work.mail-reply-draft.v1":
        if (
            result.get("goal_id") != _text(getattr(task, "goal_id", ""))
            or int(result.get("expected_goal_revision", 0) or 0) != int(getattr(task, "goal_revision", 0) or 0)
        ):
            raise TypedInputError(
                "typed_input_goal_binding_mismatch",
                "Mail reply typed input goal binding does not match the canonical task",
            )
    if capability_id == GOAL_SNAPSHOT_CAPABILITY:
        try:
            result["file_path"] = normalize_workspace_relative_path(result["file_path"])
        except (TypeError, ValueError) as exc:
            raise TypedInputError("typed_input_invalid", "file_path must be workspace-relative") from exc
    return result


def _lease(projection: Mapping[str, Any] | None) -> tuple[str | None, int | None]:
    lease = projection.get("lease") if isinstance(projection, Mapping) else None
    if not isinstance(lease, Mapping):
        return None, None
    owner = _text(lease.get("owner")) or None
    raw_fence = lease.get("fencing_token")
    if raw_fence is None:
        return owner, None
    try:
        fence = int(raw_fence)
    except (TypeError, ValueError):
        fence = None
    return owner, fence




class _WorkBoardDispatcherBase:
    """Runtime no-op base declaring shared ``WorkBoardDispatcher`` host attributes for mypy."""

    if TYPE_CHECKING:
        repository: WorkBoardRepository
        jobs: Any
        session_provider: Any
        now: Any
        runner_id: str
        general_tasks: Any
        goal_discovery: Any
        strategy_resolver: Any
        runner_session: str
        _active_worker_tasks: dict[tuple[str, str], asyncio.Task[Any]]
        _pipeline_recovery_after: datetime | None
        connection_sync_runtime: Any

        @staticmethod
        def _adapter_job_id(result: Mapping[str, Any]) -> str | None:
            ...

        async def _admit_execute_browser(
            self,
            claim: BoardDispatchClaim,
            *,
            runtime_seconds: int,
            max_attempts: int = MAX_ATTEMPTS_PER_TASK,
            max_outstanding_jobs: int = 1,
            browser_lane: Any | None = None,
        ) -> dict[str, Any]:
            ...

        async def _admit_execute_direct(
            self,
            claim: BoardDispatchClaim,
            inputs: Mapping[str, Any],
            *,
            runtime_seconds: int,
        ) -> dict[str, Any]:
            ...

        async def _admit_execute_project(
            self,
            claim: BoardDispatchClaim,
            *,
            browser_lane: Any | None = None,
            _defer_specialist: bool = False,
        ) -> dict[str, Any]:
            ...

        async def _admit_execute_research(self, claim: BoardDispatchClaim, *, runtime_seconds: int | None = None) -> dict[str, Any]:
            ...

        async def _admit_v2_browser_leaf(
            self,
            *,
            parent: Mapping[str, Any],
            step: Mapping[str, Any],
            descriptor: Mapping[str, Any],
            child_id: str,
            inputs: Mapping[str, Any],
            binding: Mapping[str, Any] | None,
        ) -> Mapping[str, Any]:
            ...

        async def _admit_v2_calendar_leaf(
            self,
            *,
            parent: Mapping[str, Any],
            step: Mapping[str, Any],
            descriptor: Mapping[str, Any],
            child_id: str,
            inputs: Mapping[str, Any],
            binding: Mapping[str, Any] | None,
        ) -> Mapping[str, Any]:
            ...

        async def _advance_linked_pipeline(self, task):
            ...

        @staticmethod
        def _attempt_parent_handoffs(attempt: WorkBoardAttempt) -> list[dict[str, Any]]:
            ...

        async def _begin_board_worker(self, task: WorkBoardTask, job_id: str, projection: Mapping[str, Any],
                                      preset_id: str, *, timeout_seconds: float):
            ...

        @staticmethod
        def _board_root_lineage_matches(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            projection: Mapping[str, Any],
            *,
            job_id: str,
            lease_owner: str,
            fencing_token: int,
        ) -> bool:
            ...

        async def _browser_assert_current(self, **binding: Any) -> bool:
            ...

        @staticmethod
        def _browser_expected_identity(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Any,
            projection: Mapping[str, Any],
            runtime_seconds: int,
            max_attempts: int = MAX_ATTEMPTS_PER_TASK,
            max_outstanding_jobs: int = 1,
            durable_job_id: str | None = None,
            routine_parent_job_id: str | None = None,
            routine_parent_fencing_token: int | None = None,
            routine_step_id: str | None = None,
        ) -> dict[str, Any]:
            ...

        @staticmethod
        def _build_procedure_child_binding(
            *,
            parent: Mapping[str, Any],
            step: Mapping[str, Any],
            descriptor: Mapping[str, Any],
            child_id: str,
            child_task: WorkBoardTask,
            child_attempt: WorkBoardAttempt,
            input_payload: Mapping[str, Any],
            child_admission_task_revision: int | None = None,
        ) -> ProcedureChildBinding:
            ...

        def _build_spec(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            *,
            runtime_seconds: int = DEFAULT_RUNTIME_SECONDS,
            _specialist_context=None,
        ) -> tuple[DurableJobSpec, dict[str, Any], str, str, int]:
            ...

        async def _calendar_preflight(
            self, task: WorkBoardTask, inputs: Mapping[str, Any],
        ) -> tuple[str | None, str | None]:
            ...

        async def _cancel_tree_readback(
            self,
            root_job_id: str,
            root: Mapping[str, Any] | None,
            receipts: list[Mapping[str, Any]],
        ) -> bool:
            ...

        async def _canonical_direct_admission(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
            *,
            runtime_seconds: int,
        ) -> tuple[Mapping[str, Any], Mapping[str, Any], dict[str, Any]]:
            ...

        @staticmethod
        def _canonical_identity_from_projection(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
            projection: Mapping[str, Any],
            *,
            procedure_binding: ProcedureChildBinding | None = None,
            communication_binding=None,
        ) -> dict[str, Any]:
            ...

        async def _capability_preflight(
            self,
            task: WorkBoardTask,
            goal: Goal,
            inputs: Mapping[str, Any],
        ) -> tuple[str | None, str | None]:
            ...

        async def _cleanup_adapter(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
            projection: Mapping[str, Any],
            *,
            reason: str,
        ) -> tuple[list[dict[str, Any]], bool]:
            ...

        async def _close_blocked_run(
            self, owner: WorkBoardOwner, task: WorkBoardTask, attempt: WorkBoardAttempt, *, reason: str,
        ) -> BoardAttemptProjection:
            ...

        async def _close_unadmitted_or_block(
            self,
            claim: BoardDispatchClaim,
            reason: str,
            *,
            retryable_input: bool = False,
        ) -> None:
            ...

        async def _complete_research_projection(self, parent_id, completed):
            ...

        async def _consume_v2_leaf_artifact(self, task: WorkBoardTask) -> None:
            ...

        async def _current_github_consent(self, task: WorkBoardTask, projection=None) -> bool:
            ...

        async def _current_readiness(self, task: WorkBoardTask) -> tuple[str | None, str | None]:
            ...

        @staticmethod
        def _direct_authority_digest(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
        ) -> str:
            ...

        @staticmethod
        def _direct_capability_version(task: WorkBoardTask) -> str:
            ...

        @staticmethod
        def _direct_expected_identity(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
            projection: Mapping[str, Any] | None = None,
            *,
            procedure_binding: ProcedureChildBinding | None = None,
        ) -> dict[str, Any]:
            ...

        @staticmethod
        def _direct_handoff_binding(attempt: WorkBoardAttempt) -> dict[str, Any]:
            ...

        @staticmethod
        def _direct_input_digest(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
        ) -> str:
            ...

        @staticmethod
        def _direct_job_identity(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
            *,
            procedure_binding: ProcedureChildBinding | None = None,
        ) -> tuple[str, str, str, str | None, str]:
            ...

        @classmethod
        def _direct_readback(
            cls,
            result: Mapping[str, Any],
            projection: Mapping[str, Any],
            job_id: str,
            *,
            communication_binding=None,
        ) -> dict[str, Any] | None:
            ...

        @staticmethod
        def _direct_run_fingerprint(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
        ) -> str:
            ...

        @classmethod
        def _direct_verified(cls, result: Mapping[str, Any], projection: Mapping[str, Any], job_id: str) -> bool:
            ...

        async def _effective_browser_limits(self, task: WorkBoardTask) -> tuple[int, int]:
            ...

        async def _effective_runtime(self, task: WorkBoardTask) -> int:
            ...

        async def _execute_direct_adapter(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
            *,
            runtime_seconds: int,
            admission_only: bool = False,
            procedure_binding: ProcedureChildBinding | None = None,
            communication_binding: CommunicationPreparationBinding | None = None,
        ) -> Mapping[str, Any]:
            ...

        async def _execute_registered(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
            *,
            job_id: str,
            parent_runtime_owner: str,
            parent_fence: int,
            runtime_seconds: int = DEFAULT_RUNTIME_SECONDS,
            resume_child=None,
        ) -> dict[str, Any]:
            ...

        async def _execute_v2_browser_leaf(
            self,
            child_task: WorkBoardTask,
            child_attempt: WorkBoardAttempt,
            child: Mapping[str, Any],
            *,
            runtime_seconds: int,
        ) -> Mapping[str, Any]:
            ...

        async def _execute_v2_calendar_leaf(
            self,
            child_task: WorkBoardTask,
            child_attempt: WorkBoardAttempt,
            child: Mapping[str, Any],
            *,
            runtime_seconds: int,
        ) -> Mapping[str, Any]:
            ...

        async def _execute_v2_leaf_adapter(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            step: Mapping[str, Any],
            descriptor: Mapping[str, Any],
            child: Mapping[str, Any],
            *,
            runtime_seconds: int,
        ) -> Mapping[str, Any]:
            ...

        def _expected_identity_for_task(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
            projection: Mapping[str, Any],
            *,
            runtime_seconds: int = DEFAULT_RUNTIME_SECONDS,
        ) -> dict[str, Any]:
            ...

        async def _expire_review_windows(self, *, now: datetime, limit: int = 100) -> int:
            ...

        @staticmethod
        def _goal_snapshot_child_lineage_matches(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            projection: Mapping[str, Any],
            *,
            child_job_id: str,
            parent_job_id: str,
            parent_fencing_token: int,
        ) -> bool:
            ...

        async def _lifecycle_step(self) -> None:
            ...

        async def _link_browser_attempt(
            self,
            claim: BoardDispatchClaim,
            job_id: str,
            projection: Mapping[str, Any],
            expected: Mapping[str, Any],
        ) -> BoardAttemptProjection:
            ...

        async def _lookup_direct_admission(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
        ) -> Mapping[str, Any] | None:
            ...

        async def _lookup_direct_job_id(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
        ) -> str | None:
            ...

        async def _lookup_linked_binding(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            inputs: Mapping[str, Any],
        ) -> str | None:
            ...

        async def _original_research_admission(self, task, *, attempt=None):
            ...

        async def _parent_handoff_context(self, task: WorkBoardTask) -> list[dict[str, Any]]:
            ...

        async def _pause_general_task(self, task, attempt, projection):
            ...

        async def _pause_repo_repair_for_operator(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            projection: Mapping[str, Any],
            *,
            reason: str,
        ) -> BoardAttemptProjection:
            ...

        async def _pause_routine_for_operator(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            projection: Mapping[str, Any],
            *,
            reason: str,
        ) -> BoardAttemptProjection:
            ...

        @staticmethod
        def _persisted_browser_identity(task, attempt, inputs, projection):
            ...

        async def _post_claim_readiness(
            self,
            claim: BoardDispatchClaim,
        ) -> tuple[str | None, str | None]:
            ...

        async def _project(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            *,
            board_revision: int,
            status: WorkBoardStatus,
            outcome: str,
            proof: Mapping[str, Any] | None = None,
            block_kind: str | None = None,
            block_reason: str | None = None,
            result_refs: Any = None,
            artifact_refs: Any = None,
            reconciled_github_root: Mapping[str, Any] | None = None,
            lease_owner: str | None = None,
            communication_binding=None,
        ) -> BoardAttemptProjection:
            ...

        async def _project_blocked(
            self,
            claim: BoardDispatchClaim,
            block_kind: str,
            reason: str,
        ) -> None:
            ...

        async def _project_cancel_result(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            root: Mapping[str, Any] | None,
            receipts: list[Mapping[str, Any]],
            *,
            cleanup_proven: bool,
        ) -> BoardAttemptProjection:
            ...

        async def _project_precontact_block(self, task, attempt, outcome):
            ...

        async def _project_v2_child(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            projection: Mapping[str, Any],
            result: Mapping[str, Any],
            *,
            proof: Mapping[str, Any] | None,
        ) -> None:
            ...

        @stage_package_readiness
        async def _readiness(
            self,
            task: WorkBoardTask,
            *,
            _claimed_attempt: WorkBoardAttempt | None = None,
        ) -> tuple[str | None, str | None]:
            ...

        async def _reconcile_linked_failure(
            self,
            claim: BoardDispatchClaim,
            workflow_run_id: str,
        ) -> bool:
            ...

        async def _recover_linked_pipelines(self):
            ...

        async def _refresh_claim(self, claim: BoardDispatchClaim) -> BoardDispatchClaim:
            ...

        async def _refresh_general_task_dispatch(self, task, attempt, job_id):
            ...

        async def _refuse_board_worker(self, job_id: str, exc: BaseException,
                                       projection: Mapping[str, Any]) -> dict[str, Any]:
            ...

        async def _related_source_references(self, task, inputs, before_boundary, bindings):
            ...

        @staticmethod
        def _repo_repair_authority_payload(
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            *,
            input_digest: str,
            preflight: Any | None = None,
        ) -> dict[str, Any]:
            ...

        async def _repo_repair_goal_window(self, task: WorkBoardTask) -> datetime | None:
            ...

        async def _research_strategy(self, task):
            ...

        async def _resume_github_followthrough(
            self,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            job_id: str,
            projection: Mapping[str, Any],
        ) -> tuple[Mapping[str, Any], dict[str, Any]]:
            ...

        async def _resume_native_general_task(self, owner, task_id, request):
            ...

        async def _routine_external_preflight(
            self,
            task: WorkBoardTask,
            selected_version: Mapping[str, Any],
        ) -> tuple[str | None, str | None]:
            ...

        async def _routine_recovery_session_error(
            self,
            task: WorkBoardTask,
        ) -> tuple[str | None, str | None]:
            ...

        async def _settle_parent(
            self,
            job_id: str,
            owner: str,
            fence: int,
            outcome: Mapping[str, Any],
        ) -> None:
            ...

        async def _stop_attempt_tree(
            self,
            task: WorkBoardTask,
            active: WorkBoardAttempt,
            inputs: Mapping[str, Any],
            projection: Mapping[str, Any],
            *,
            reason: str,
            reason_code: str,
        ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, bool]:
            ...

        async def _stopped_run_tree(
            self, task: WorkBoardTask, attempt: WorkBoardAttempt | None,
        ) -> list[WorkflowRunState] | None:
            ...

        async def _validate_procedure_child_binding(
            self,
            binding: ProcedureChildBinding,
            *,
            projection: Mapping[str, Any] | None = None,
        ) -> None:
            ...

        async def _validate_v2_parent_board_binding(
            self,
            *,
            parent: Mapping[str, Any],
            parent_id: str,
            parent_fencing_token: int,
        ) -> None:
            ...

        async def _validate_v2_parent_current(self, **binding: Any) -> bool:
            ...

        async def _validate_v2_replay_binding(
            self,
            *,
            parent: Mapping[str, Any],
            child: Mapping[str, Any],
            checkpoint: Mapping[str, Any],
            step: Mapping[str, Any],
            expected_child_id: str,
        ) -> Mapping[str, Any] | None:
            ...

        async def _verify_cpu_completion(self, task, attempt, inputs, projection, proof):
            ...

        @staticmethod
        def _workflow_readback(projection: Mapping[str, Any], job_id: str) -> dict[str, Any] | None:
            ...

        async def blocked_run_closable(self, task: WorkBoardTask, attempt: WorkBoardAttempt | None) -> bool:
            ...

        async def cancel_research(self, owner, task_id, request):
            ...

        async def cancel_task(
            self,
            owner: WorkBoardOwner,
            task_id: str,
            *,
            expected_revision: int,
            reason: str = "operator_cancelled",
            intent_guard=None,
            authority_commit=None,
        ) -> BoardAttemptProjection:
            ...

        async def control_general_task(self, owner, task_id, *, expected_revision, action, authority_check=None, authority_commit=None):
            ...

        async def drain_attempt_past_bound(self, task_id: str, attempt_id: str, *,
                                           reason: str = "dispatch_drain_timeout") -> dict[str, Any]:
            ...

        async def reconcile_linked_attempts(self, *, now: datetime | None = None) -> list[str]:
            ...

        async def reconcile_pending_attempts(self, *, now: datetime | None = None) -> list[str]:
            ...

        async def recover_expired_near_finance(self, *, now):
            ...

        async def recover_research(self, owner, task_id, request):
            ...

        async def release_refused_draft(self, owner: WorkBoardOwner, task_id: str) -> None:
            ...

        async def resume_general_task(self, owner, task_id, request):
            ...

        async def resume_routine_attempt_for_operator_recovery(
            self,
            owner: WorkBoardOwner,
            task: WorkBoardTask,
            attempt: WorkBoardAttempt,
            parent_projection: Mapping[str, Any],
            *,
            expected_revision: int,
        ) -> BoardAttemptProjection:
            ...

        async def revise_paused_general_task(self, owner, task_id, request):
            ...

        async def run_pass(self) -> dict[str, Any]:
            ...

        async def validate_retry(
            self,
            owner: WorkBoardOwner,
            task_id: str,
            *,
            expected_revision: int,
        ) -> None:
            ...

        async def validate_unblock(
            self,
            owner: WorkBoardOwner,
            task_id: str,
            *,
            expected_revision: int,
        ) -> None:
            ...

        async def _validate_communication_preparation_binding(
            self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any],
            capability_id: str, procedure_binding: ProcedureChildBinding | None,
            communication_binding: CommunicationPreparationBinding,
        ) -> None: ...

        async def _execute_direct_near_text(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, admission_only: bool) -> Mapping[str, Any]: ...

        async def _execute_direct_opportunity_preference(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, admission_only: bool) -> Mapping[str, Any]: ...

        async def _execute_direct_document_compare(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, runtime_seconds: int, admission_only: bool) -> Mapping[str, Any]: ...

        async def _execute_direct_tool_package(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, runtime_seconds: int, admission_only: bool) -> Mapping[str, Any]: ...

        async def _execute_direct_evidence_dossier(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, runtime_seconds: int, admission_only: bool) -> Mapping[str, Any]: ...

        async def _execute_direct_routine_v2(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, runtime_seconds: int, admission_only: bool) -> Mapping[str, Any]: ...

        async def _execute_direct_research_watch(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, handoff_kwargs: Mapping[str, Any], admission_only: bool) -> Mapping[str, Any]: ...

        async def _execute_direct_repo_change(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, runtime_seconds: int, board_binding: str, handoff_kwargs: Mapping[str, Any], admission_only: bool) -> Mapping[str, Any]: ...

        async def _execute_direct_github_followthrough(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, board_binding: str, handoff_kwargs: Mapping[str, Any], admission_only: bool) -> Mapping[str, Any]: ...

        async def _execute_direct_routine_v1(self, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any], *, runtime_seconds: int, board_binding: str, handoff_kwargs: Mapping[str, Any], admission_only: bool) -> Mapping[str, Any]: ...

        async def _assert_calendar_meeting_prep_current(
            self, *, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any],
            job_id: str, capability_id: str, calendar_id: str, input_digest: str, authority_digest: str,
            expected_calendar_authority: Any, persisted_datetime: Any, raise_calendar_guard_error: Callable[[str], NoReturn],
            procedure_binding: ProcedureChildBinding | None,
            communication_binding: CommunicationPreparationBinding | None,
        ) -> None: ...

        async def _finalize_calendar_meeting_prep_receipt(
            self, *, task: WorkBoardTask, attempt: WorkBoardAttempt, inputs: Mapping[str, Any],
            job_id: str, capability_id: str, calendar_id: str, connection: Any, consent: Any,
            result: Mapping[str, Any], effective_route: Mapping[str, Any] | None,
            related_sources: Any, related_bindings: list[Any], input_digest: str, authority_digest: str,
            expected_calendar_authority: Any, persisted_datetime: Any, assert_calendar_current: Any,
            procedure_binding: ProcedureChildBinding | None,
            communication_binding: CommunicationPreparationBinding | None,
        ) -> Mapping[str, Any]: ...

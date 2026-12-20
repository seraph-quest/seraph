"""Readiness checks, preflight helpers, and project/browser/research/direct admission."""

from __future__ import annotations

import asyncio
from copy import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Mapping, cast
import uuid

from sqlalchemy import and_, func, or_
from sqlmodel import col, select

from config.settings import settings
from src.approval.repository import fingerprint_tool_call
from src.auth.service import AuthFailure
from src.db.engine import get_session
from src.db.models import (
    Goal,
    GuardianRoutine,
    GuardianRoutineVersion,
    WorkBoardAttempt,
    WorkBoardInputArtifact,
    WorkBoardLink,
    WorkBoardStatus,
    WorkBoardTask,
    WorkflowRunState,
)
from src.goals.repository import deserialize_admission_budget, deserialize_success_criterion
from src.guardian.goal_snapshot_to_file import (
    CAPABILITY_ID as GOAL_SNAPSHOT_CAPABILITY,
    CAPABILITY_VERSION as GOAL_SNAPSHOT_VERSION,
)
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
from src.utils.clock import get_clock
from src.vault import decrypt
from src.work_board.authored_packages import (
    capability_spec,
    is_authored,
    is_tool_package,
    stage_package_readiness,
)
from src.work_board.communication_contracts import CommunicationPreparationBinding
from src.work_board.contracts import PROCEDURE_LEAF_SCOPE
from src.work_board.dispatcher_contracts import (
    DEFAULT_RUNTIME_SECONDS,
    DISPATCHER_PRINCIPAL,
    DISPATCHER_SERVICE,
    DISPATCHER_SESSION,
    MAX_ATTEMPTS_PER_TASK,
    MAX_RUNTIME_SECONDS,
    ProcedureChildBinding,
    REGISTERED_CAPABILITIES,
    TypedInputError,
    _BOARD_DRAFT_CAPABILITIES,
    _CAPABILITY_MODEL_ROUTES,
    _NOT_ADOPTED_SUMMARY,
    _SHA256,
    _TYPED_INPUT_FAILURE_CODES,
    _WorkBoardDispatcherBase,
    _as_list,
    _as_mapping,
    _board_attempt_uuid,
    _browser_cleanup_receipt_proven,
    _browser_verified_artifact_reference,
    _capability_route_block,
    _dispatcher_cls,
    _draft_model_route_ready,
    _github_approval_block_projection,
    _google_seam_refusal_code,
    _google_source_admission,
    _google_source_seam,
    _lease,
    _load_json_mapping,
    _mapping_field,
    _near_known_cost_failure,
    _now,
    _preflight_recovery_action,
    _repair_approval_resume_recovery_ready,
    _resolve_approval_repository,
    _resolve_authenticate_session,
    _resolve_parse_typed_input,
    _resolve_require_dispatch_active,
    _resolve_research_cancel_wait_seconds,
    _safe_digest,
    _safe_error_code,
    _stable_reason_code,
    _status,
    _text,
    registered_executor_id,
)
from src.work_board.repository import (
    BoardAttemptProjection,
    BoardDispatchClaim,
    BoardError,
    BoardRevisionConflict,
    WorkBoardOwner,
    _utc_datetime,
    effective_browser_limits,
)
from src.workflows.inference_accounting import InferenceAccountingError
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
)

logger = logging.getLogger("src.work_board.dispatcher")


class DispatcherAdmissionMixin(_WorkBoardDispatcherBase):
    """Readiness, preflight, and execution admission for project, browser, research, and direct tasks."""

    async def _effective_runtime(self, task: WorkBoardTask) -> int:
        """Resolve the current goal admission deadline, never from card input."""

        if task.capability_id == "memory.opportunity-preference.v1":
            return 30
        if task.pipeline_operation_id:
            from src.work_board.pipelines import runtime_guard, utc, now
            _row, operation = await runtime_guard(task, session_provider=self.session_provider)
            remaining = int((utc(datetime.fromisoformat(operation["deadline_at"])) - now()).total_seconds())
            hard_cap = 180 if task.capability_id == "browser.public-task.v1" else 30
            if remaining < 1:
                raise BoardError("pipeline_expired", "The original operation has no remaining execution time", status_code=409)
            return min(hard_cap, remaining)

        async with self.session_provider() as db:
            goal = (
                await db.execute(
                    select(Goal).where(
                        Goal.id == task.goal_id,
                        Goal.owner_principal_id == task.owner_principal_id,
                        Goal.owner_session_id == task.owner_session_id,
                        Goal.revision == task.goal_revision,
                    )
                )
            ).scalar_one_or_none()
        if goal is None:
            return min(DEFAULT_RUNTIME_SECONDS, 180) if _text(task.capability_id) == "browser.public-task.v1" else DEFAULT_RUNTIME_SECONDS
        budget = deserialize_admission_budget(goal)
        configured = int(getattr(budget, "max_runtime_seconds", DEFAULT_RUNTIME_SECONDS)) if budget else DEFAULT_RUNTIME_SECONDS
        hard_cap = (180 if _text(task.capability_id) == "browser.public-task.v1" else
            300 if _text(task.capability_id) == "work.research-dossier.v1" else
            10 if is_tool_package(_text(task.capability_id)) else MAX_RUNTIME_SECONDS)
        return max(1, min(configured, hard_cap))

    async def _repo_repair_goal_window(self, task: WorkBoardTask) -> datetime | None:
        """Read the owner-bound Goal window used by physical repair execution.

        The durable projection already carries its own deadline.  This second
        bound keeps a late restart from outliving the canonical Goal row when
        an operator shortens the Goal window after admission.
        """

        async with self.session_provider() as db:
            goal = (
                await db.execute(
                    select(Goal).where(
                        Goal.id == task.goal_id,
                        Goal.owner_principal_id == task.owner_principal_id,
                        Goal.owner_session_id == task.owner_session_id,
                        Goal.revision == task.goal_revision,
                    )
                )
            ).scalar_one_or_none()
        return getattr(goal, "due_date", None) if goal is not None else None

    async def _effective_browser_limits(self, task: WorkBoardTask) -> tuple[int, int]:
        """Read the current owner-bound goal budget for the browser adapter."""

        if _text(task.capability_id) != "browser.public-task.v1":
            return MAX_ATTEMPTS_PER_TASK, 1
        async with self.session_provider() as db:
            goal = (
                await db.execute(
                    select(Goal).where(
                        Goal.id == task.goal_id,
                        Goal.owner_principal_id == task.owner_principal_id,
                        Goal.owner_session_id == task.owner_session_id,
                        Goal.revision == task.goal_revision,
                    )
                )
            ).scalar_one_or_none()
        attempts, outstanding = effective_browser_limits(goal)
        return (attempts, 1) if task.pipeline_operation_id else (attempts, outstanding)

    async def _post_claim_readiness(
        self,
        claim: BoardDispatchClaim,
    ) -> tuple[str | None, str | None]:
        """Recheck authority while preserving the exact claimed attempt.

        The ordinary readiness path intentionally counts every persisted
        attempt because it runs before a new claim.  After the repository has
        atomically created the current attempt, that same count would reject
        the final allowed attempt against itself.  Run the normal check first
        so all existing authority races keep their original behavior; only an
        ``attempt_limit`` result may be reconsidered, and only after the
        server-owned attempt binding is proved against the live database row.
        """

        error, reason = await self._readiness(claim.task)
        if error != "attempt_limit":
            return error, reason
        return await self._readiness(claim.task, _claimed_attempt=claim.attempt)

    @stage_package_readiness
    async def _readiness(
        self,
        task: WorkBoardTask,
        *,
        _claimed_attempt: WorkBoardAttempt | None = None,
    ) -> tuple[str | None, str | None]:
        """Check live owner/goal authority before a claim is made.

        ``_claimed_attempt`` is a private dispatcher-only proof used after an
        atomic claim.  It can exempt exactly that current attempt from the
        persisted attempt count; callers cannot provide this context through
        an API input or a public retry request.
        """
        from src.work_board.channel_capture import staged_captured_source_identity
        with staged_captured_source_identity():

            from src.guardian.opportunity_plans import stage_accepted_plan_task
            try:
                async with self.session_provider() as db:
                    await stage_accepted_plan_task(db, task, attempt=_claimed_attempt)
            except Exception as exc:
                code = getattr(exc, "code", "pipeline_source_changed")
                return code, "The current linked plan authority must be reviewed"
            if task.pipeline_operation_id or task.capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
                from src.work_board.pipelines import runtime_guard
                try:
                    await runtime_guard(task, session_provider=self.session_provider)
                except BoardError as exc:
                    return exc.code, str(exc)

            try:
                operator = await _resolve_authenticate_session(task.owner_session_id, touch=False)
            except AuthFailure as exc:
                # The explicit test bypass is only a test configuration facility;
                # production always requires a persisted, live operator session.
                if not (
                    settings.deployment_environment == "test"
                    and settings.operator_auth_allow_unauthenticated_tests
                    and task.owner_session_id == "test-auth-bypass"
                    and task.owner_principal_id == "operator:test-bypass"
                ):
                    return exc.code, "The task owner session is not valid"
                operator = None
            if operator is not None and str(operator.principal.principal_id) != str(task.owner_principal_id):
                return "owner_mismatch", "The task owner session belongs to another principal"
            async with self.session_provider() as db:
                goal = (
                    await db.execute(
                        select(Goal).where(
                            Goal.id == task.goal_id,
                            Goal.owner_principal_id == task.owner_principal_id,
                            Goal.owner_session_id == task.owner_session_id,
                        )
                    )
                ).scalar_one_or_none()
                if goal is not None and _text(task.capability_id) == "browser.public-task.v1":
                    max_attempts, _max_outstanding_jobs = effective_browser_limits(goal)
                    attempt_count = int(
                        await db.scalar(
                            select(func.count(col(WorkBoardAttempt.attempt_id))).where(
                                WorkBoardAttempt.task_id == task.task_id
                            )
                        )
                        or 0
                    )
                    claimed_attempt_is_current = False
                    if _claimed_attempt is not None:
                        current_task = await db.scalar(
                            select(WorkBoardTask).where(
                                WorkBoardTask.task_id == task.task_id,
                                WorkBoardTask.owner_principal_id == task.owner_principal_id,
                                WorkBoardTask.owner_session_id == task.owner_session_id,
                            )
                        )
                        current_attempt = await db.scalar(
                            select(WorkBoardAttempt).where(
                                WorkBoardAttempt.attempt_id == _claimed_attempt.attempt_id,
                                WorkBoardAttempt.task_id == task.task_id,
                            )
                        )
                        now = _utc_datetime(self.now())
                        claimed_attempt_is_current = bool(
                            current_task is not None
                            and current_task.status is WorkBoardStatus.running
                            and int(current_task.task_revision) == int(task.task_revision)
                            and int(current_task.task_revision)
                            == int(_claimed_attempt.task_revision_at_claim) + 1
                            and current_attempt is not None
                            and current_attempt.task_id == task.task_id
                            and current_attempt.task_revision_at_claim == _claimed_attempt.task_revision_at_claim
                            and current_attempt.lease_owner == _claimed_attempt.lease_owner == self.runner_id
                            and int(current_attempt.fencing_token or 0) == int(_claimed_attempt.fencing_token or 0)
                            and int(current_attempt.fencing_token or 0) > 0
                            and current_attempt.ended_at is None
                            and current_attempt.cancel_requested_at is None
                            and current_attempt.lease_expires_at is not None
                            and _utc_datetime(current_attempt.lease_expires_at) > now
                        )
                    effective_attempt_count = attempt_count - int(claimed_attempt_is_current)
                    if effective_attempt_count >= max_attempts:
                        return "attempt_limit", "The board attempt limit has been exhausted"
            if goal is None:
                return "goal_not_found_or_not_owned", "The task goal is missing or owned by another operator"
            if int(goal.revision or 0) != int(task.goal_revision):
                return "goal_revision_stale", "The task goal revision is stale"
            goal_status = _text(getattr(goal.status, "value", goal.status))
            if _text(task.capability_id) == "browser.public-task.v1" and goal_status != "active":
                # Browser work must be admitted against an active canonical goal
                # before the Ready claim. Generic board tasks retain their draft
                # planning/readiness behavior, but a browser claim cannot be
                # allowed to fail later at durable admission.
                return "goal_not_admitted", "The browser task goal is not active"
            if goal_status and goal_status not in {"active", "draft"}:
                return "goal_not_admitted", "The task goal is not currently executable"
            async with self.session_provider() as db:
                parent_rows = list(
                    (
                        await db.execute(
                            select(WorkBoardTask, WorkBoardLink)
                            .join(
                                WorkBoardLink,
                                col(WorkBoardTask.task_id) == col(WorkBoardLink.parent_task_id),
                            )
                            .where(
                                WorkBoardLink.child_task_id == task.task_id,
                                WorkBoardLink.owner_principal_id == task.owner_principal_id,
                                WorkBoardLink.owner_session_id == task.owner_session_id,
                                WorkBoardTask.owner_principal_id == task.owner_principal_id,
                                WorkBoardTask.owner_session_id == task.owner_session_id,
                            )
                        )
                    ).all()
                )
                if any(
                    parent.status is not WorkBoardStatus.done
                    for parent, _link in parent_rows
                ):
                    return "dependency_unfinished", "Every blocking parent must be Done before dispatch"
                from src.work_board.review import _HANDOFF_RECONCILIATION_REASON

                if any(not link.current_handoff_id for _parent, link in parent_rows):
                    return "handoff_materialization_required", _HANDOFF_RECONCILIATION_REASON
                if parent_rows:
                    from src.work_board.review import current_handoff_is_verified

                    owner = WorkBoardOwner(
                        principal_id=task.owner_principal_id,
                        session_id=task.owner_session_id,
                    )
                    for parent, link in parent_rows:
                        if not await current_handoff_is_verified(db, owner, parent, task, link):
                            return "handoff_materialization_required", _HANDOFF_RECONCILIATION_REASON
            capability_id = _text(task.capability_id)
            spec = capability_spec(capability_id)
            if spec is None:
                return "capability_unregistered", "The task names no registered Seraph capability"
            expected_executor = registered_executor_id(capability_id)
            if not expected_executor:
                return "capability_unregistered", "The task names no registered Seraph capability"
            if not _text(task.executor_id):
                return "executor_missing", "The task has no registered executor"
            if isinstance(task, WorkBoardTask) and _text(task.executor_id) != expected_executor:
                return "executor_lane_mismatch", "The task executor does not match the registered capability lane"
            if not _text(task.typed_input_ref) or not _text(task.typed_input_digest):
                return "typed_input_missing", "The task has no complete typed input reference"
            if (capability_id in {"agent.task.v1", "browser.public-task.v1", "work.research-dossier.v1", "work.json-format.v1", "work.document-compare.v1", "inference.near-text.v1"} or is_authored(capability_id)) and not _text(task.input_artifact_id):
                return "browser_input_artifact_required", "Public browser tasks require a server-bound input artifact"
            if capability_id in {"agent.task.v1", "browser.public-task.v1", "work.research-dossier.v1", "work.json-format.v1", "work.document-compare.v1", "inference.near-text.v1"} or is_authored(capability_id):
                # Browser inputs are resolved through the owner-bound artifact
                # lifecycle before promotion. This checks the current state,
                # expiry, task/goal/capability binding and bounded nofollow
                # payload digest rather than treating a workspace path as proof
                # that the reservation is still executable.
                try:
                    from src.work_board.input_artifacts import resolve_input_artifact_for_task

                    async with self.session_provider() as db:
                        from src.work_board.channel_capture import check_current_captured_task_source
                        current_task = await self.repository.get_task(db, WorkBoardOwner(principal_id=task.owner_principal_id, session_id=task.owner_session_id), task.task_id)
                        await check_current_captured_task_source(db, WorkBoardOwner(principal_id=task.owner_principal_id, session_id=task.owner_session_id), current_task)
                        resolved_artifact = await resolve_input_artifact_for_task(
                            db,
                            WorkBoardOwner(
                                principal_id=task.owner_principal_id,
                                session_id=task.owner_session_id,
                            ),
                            artifact_id=_text(task.input_artifact_id),
                            goal_id=task.goal_id,
                            goal_revision=task.goal_revision,
                            capability_id=capability_id,
                            expected_task_id=task.task_id,
                        )
                    if (
                        resolved_artifact.row.state != "bound"
                        or resolved_artifact.row.bound_task_id != task.task_id
                        or resolved_artifact.row.typed_input_ref != task.typed_input_ref
                        or resolved_artifact.row.payload_sha256 != task.typed_input_digest
                    ):
                        return "typed_input_digest_mismatch", "The browser input artifact is not bound to the current task"
                    inputs = resolved_artifact.input
                except BoardError as exc:
                    return exc.code, str(exc)
                except Exception as exc:
                    return "typed_input_unavailable", f"The browser input artifact could not be checked ({type(exc).__name__})"
            else:
                try:
                    inputs = _resolve_parse_typed_input(task)
                except TypedInputError as exc:
                    return exc.code, str(exc)
            if capability_id == GOAL_SNAPSHOT_CAPABILITY:
                criterion = deserialize_success_criterion(goal)
                if criterion is None:
                    return (
                        "goal_snapshot_criterion_missing",
                        "GoalSnapshot requires a canonical success criterion before dispatch",
                    )
                if criterion.verifier_kind is None:
                    return (
                        "goal_snapshot_verifier_missing",
                        "GoalSnapshot requires a configured success criterion verifier before dispatch",
                    )
                if not criterion.evidence_refs:
                    return (
                        "goal_snapshot_evidence_missing",
                        "GoalSnapshot requires canonical criterion evidence before dispatch",
                    )
            return await self._capability_preflight(task, goal, inputs)

    async def _current_readiness(self, task: WorkBoardTask) -> tuple[str | None, str | None]:
        """Return the complete provider-free admission result for recovery.

        ``_readiness`` owns the live owner, goal, dependency, typed-input, and
        capability/authority checks.  Recovery also has to honor the same
        schedule gate used by the board admission query.  Keep that final
        check beside the dispatcher seam so operator unblock and the managed
        pass cannot disagree about whether a formerly Ready task is eligible
        to return to Ready.
        """
        readiness_error, readiness_reason = await self._readiness(task)
        if readiness_error:
            return readiness_error, readiness_reason
        if task.scheduled_at is not None and _utc_datetime(task.scheduled_at) > _utc_datetime(self.now()):
            return "scheduled_not_due", "The task schedule has not reached its execution eligibility time"
        return None, None

    async def _calendar_preflight(
        self, task: WorkBoardTask, inputs: Mapping[str, Any],
    ) -> tuple[str | None, str | None]:
        """The calendar adapter's own authority checks, made before an attempt is spent."""

        from src.db.models import CalendarEventBinding, CalendarReadConsent, GoogleServiceConnection

        if task.idempotency_scope == PROCEDURE_LEAF_SCOPE:
            return "procedure_step_only", "This step runs only inside its procedure"

        def owned(model, *conditions):
            return select(model).where(*conditions, model.owner_principal_id == task.owner_principal_id,
                model.owner_session_id == task.owner_session_id).execution_options(populate_existing=True)
        async with self.session_provider() as db:
            try:
                from src.work_board.input_artifacts import resolve_input_artifact_for_task
                saved = (await resolve_input_artifact_for_task(
                    db, WorkBoardOwner(principal_id=task.owner_principal_id, session_id=task.owner_session_id),
                    artifact_id=_text(task.input_artifact_id), goal_id=task.goal_id,
                    goal_revision=int(task.goal_revision), capability_id="calendar.meeting-prep.v1",
                    expected_task_id=task.task_id, now=self.now())).row
                current_input = (saved.state == "bound" and saved.bound_task_id == task.task_id
                                 and saved.payload_sha256 == task.typed_input_digest)
            except BoardError:
                current_input = False
            if not current_input:
                return "calendar_revision_stale", "The saved meeting selection expired or changed; select the meeting again"
            consent = await db.scalar(owned(CalendarReadConsent,
                CalendarReadConsent.consent_id == _text(inputs.get("consent_id"))))
            event = await db.scalar(owned(CalendarEventBinding,
                CalendarEventBinding.event_binding_id == _text(inputs.get("event_binding_id"))))
            connection = await db.scalar(owned(GoogleServiceConnection,
                GoogleServiceConnection.connection_id == event.connection_id)) if event is not None else None
        if consent is None or event is None or connection is None:
            return "calendar_binding_unavailable", "The selected meeting or its Calendar consent is unavailable"
        if (consent.state != "active" or _utc_datetime(consent.expires_at) <= _utc_datetime(self.now())
                or consent.goal_id != task.goal_id or int(consent.goal_revision or 0) != int(task.goal_revision or 0)):
            return "calendar_consent_unavailable", "The Calendar consent is no longer active for this Goal"
        if consent.allow_remote_model is not True:
            return "calendar_remote_model_consent_required", "The Calendar consent does not allow a model to prepare the meeting"
        if connection.state != "active":
            return "calendar_connection_unavailable", "The Calendar connection is not active"
        try:
            same_calendar = decrypt(consent.calendar_id) == decrypt(event.calendar_id_private)
            decrypt(event.provider_event_id_private)
        except Exception:
            return "calendar_binding_unavailable", "The selected meeting cannot be read"
        if (
            not same_calendar
            or event.state != "selected"
            or event.consent_id != consent.consent_id
            or consent.connection_id != connection.connection_id
            or int(event.connection_revision or 0) != int(connection.revision or 0)
            or int(consent.connection_revision or 0) != int(connection.revision or 0)
            or int(event.consent_revision or 0) != int(consent.revision or 0)
            or int(event.revision or 0) != int(inputs.get("expected_event_binding_revision") or 0)
            or event.event_revision != _text(inputs.get("event_revision"))
            or event.calendar_list_revision != _text(inputs.get("calendar_list_revision"))
            or int(consent.revision or 0) != int(inputs.get("expected_consent_revision") or 0)
            or int(connection.revision or 0) != int(inputs.get("expected_connection_revision") or 0)
        ):
            return "calendar_revision_stale", "The meeting, its consent or the Calendar connection changed; select the meeting again"
        return None, None

    async def _routine_external_preflight(
        self,
        task: WorkBoardTask,
        selected_version: Mapping[str, Any],
    ) -> tuple[str | None, str | None]:
        """Require current owner authority and the reviewed GitHub destination."""

        try:
            from src.extensions.github_followthrough import GitHubFollowthroughService

            connection = await GitHubFollowthroughService().get_connection(task.owner_principal_id)
            if not isinstance(connection, Mapping) or _text(connection.get("mode")) != "active":
                return "github_connection_not_active", "The procedure's GitHub connection is not currently active"
            if not bool(connection.get("credential_configured")):
                return "credential_not_configured", "The procedure's GitHub credential is not currently configured"
            bound_repository = _text(selected_version.get("source_repository"))
            if bound_repository and _text(connection.get("repository")) != bound_repository:
                return "github_repository_changed", "The active GitHub connection no longer matches the reviewed procedure destination"
            operator = await _resolve_authenticate_session(task.owner_session_id, touch=False)
            if _text(getattr(operator, "session_id", None)) != _text(task.owner_session_id):
                return "owner_session_invalid", "The procedure owner session is no longer current"
            principal = getattr(operator, "principal", None)
            if _text(getattr(principal, "principal_id", None)) != _text(task.owner_principal_id):
                return "owner_mismatch", "The procedure owner session belongs to a different operator"
            from src.extensions.github_consent import require_followthrough_consent
            await require_followthrough_consent(principal=task.owner_principal_id,
                root=task.owner_session_id, action=selected_version.get("source_action"),
                repository=bound_repository or None, revision=connection["revision"])
            return None, None
        except AuthFailure as exc:
            return exc.code, "The procedure owner session is no longer valid"
        except Exception as exc:
            return _safe_error_code(exc), "The procedure's GitHub prerequisite could not be verified"

    async def _routine_recovery_session_error(
        self,
        task: WorkBoardTask,
    ) -> tuple[str | None, str | None]:
        """Require the persisted routine owner session to still be current."""

        try:
            operator = await _resolve_authenticate_session(task.owner_session_id, touch=False)
        except AuthFailure as exc:
            if not (
                settings.deployment_environment == "test"
                and settings.operator_auth_allow_unauthenticated_tests
                and task.owner_session_id == "test-auth-bypass"
                and task.owner_principal_id == "operator:test-bypass"
            ):
                return exc.code, "The routine owner session is no longer valid"
            operator = None
        except Exception as exc:
            return _safe_error_code(exc), "The routine owner session could not be revalidated"
        if operator is None:
            return None, None
        if _text(getattr(operator, "session_id", None)) != _text(task.owner_session_id):
            return "owner_session_invalid", "The routine owner session is no longer current"
        principal = getattr(operator, "principal", None)
        if _text(getattr(principal, "principal_id", None)) != _text(task.owner_principal_id):
            return "owner_mismatch", "The routine owner session belongs to another operator"
        return None, None

    def _build_spec(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        *,
        runtime_seconds: int = DEFAULT_RUNTIME_SECONDS,
        _specialist_context=None,
    ) -> tuple[DurableJobSpec, dict[str, Any], str, str, int]:
        if _text(task.capability_id) not in {GOAL_SNAPSHOT_CAPABILITY, "agent.task.v1"}:
            raise TypedInputError(
                "adapter_root_owned_by_capability",
                "Only GoalSnapshot uses the work-board wrapper root",
            )
        expected_executor = registered_executor_id(_text(task.capability_id))
        if not expected_executor or (
            getattr(task, "status", None) is not None
            and _text(task.executor_id) != expected_executor
        ):
            raise TypedInputError(
                "executor_lane_mismatch",
                "The task executor does not match the registered capability lane",
            )
        inputs = _resolve_parse_typed_input(task)
        runtime_seconds = max(1, min(runtime_seconds, MAX_RUNTIME_SECONDS))
        if task.capability_id == "agent.task.v1":
            runtime_seconds = min(runtime_seconds, inputs["task_input"]["limits"]["wall_seconds"])
        job_id = f"work-board:{task.task_id}:{attempt.attempt_id}"
        general = task.capability_id == "agent.task.v1"
        if general and task.idempotency_key.startswith("specialist:") and _specialist_context is None:
            raise TypedInputError("specialist_delegation_binding_required", "Use the original reserved child owner")
        owner_principal = task.owner_principal_id if general else DISPATCHER_PRINCIPAL
        owner_kind = "user" if general else "service"
        service_id = None if general else DISPATCHER_SERVICE
        declared_authority = {
            "principal": owner_principal,
            "owner_kind": owner_kind,
            "service_id": service_id,
            "session_id": task.owner_session_id,
            "goal_owner_principal_id": task.owner_principal_id,
            "goal_owner_session_id": task.owner_session_id,
            "capability_id": task.capability_id,
            "capability_version": REGISTERED_CAPABILITIES[_text(task.capability_id)].version,
            "finite_authority": True,
            "budget_microusd": 0,
            "limits": {
                "runtime_seconds": runtime_seconds,
                "max_attempts": 1 if general else MAX_ATTEMPTS_PER_TASK,
            },
        }
        safe_inputs = {
            "task_id": task.task_id,
            "attempt_id": attempt.attempt_id,
            "capability_id": task.capability_id,
            "typed_input_ref": task.typed_input_ref,
            "typed_input_digest": task.typed_input_digest,
            **inputs,
        }
        parent_handoffs = self._attempt_parent_handoffs(attempt)
        if parent_handoffs:
            safe_inputs["parent_handoff_context"] = parent_handoffs
            safe_inputs["parent_handoff_digest"] = _text(attempt.parent_handoff_digest)
        deadline = self.now() + timedelta(seconds=runtime_seconds)
        if general:
            from src.work_board.contracts import GeneralTaskEnvelope
            envelope = GeneralTaskEnvelope.model_validate(inputs)
            if envelope.proposal_group is None:
                raise TypedInputError("general_task_provenance_missing", "Original task deadline requires proposal provenance")
            deadline = min(envelope.proposal_group.original_deadline_at,
                _utc_datetime(cast(datetime, attempt.started_at)) + timedelta(seconds=runtime_seconds))
        spec = DurableJobSpec(
            identity=DurableJobIdentity(
                job_id=job_id,
                owner_kind=owner_kind,
                owner_principal_id=owner_principal,
                job_kind=_text(task.capability_id),
                capability_version=REGISTERED_CAPABILITIES[_text(task.capability_id)].version,
                idempotency_scope="work-board-attempt",
                idempotency_key=f"{task.task_id}:{attempt.attempt_id}",
            ),
            inputs=safe_inputs,
            session_id=task.owner_session_id,
            conversation_id=task.owner_session_id,
            operator_session_id=task.owner_session_id,
            goal_id=task.goal_id,
            goal_revision=task.goal_revision,
            priority=task.priority,
            resource_claims=(f"executor:{expected_executor}",),
            declared_authority=declared_authority,
            deadline_at=deadline,
            max_attempts=1,
            service_id=service_id,
            run_fingerprint=_safe_digest(safe_inputs),
            budget_microusd=0,
        )
        if _specialist_context is not None:
            from dataclasses import replace
            context = _specialist_context
            if (not general or task.idempotency_key != context.reservation.child_publication_key
                or task.origin_thread_id != context.callback.run_identity):
                raise TypedInputError("specialist_delegation_binding_required", "Original specialist publication required")
            declared_authority = {**declared_authority,
                "specialist_delegation_invocation_id": context.callback.run_identity,
                "specialist_delegation_request_digest": context.reservation.delegation_request_digest,
                "specialist_original_parent_id": context.parent.run_identity}
            spec = replace(spec, parent_job_id=context.callback.run_identity,
                parent_fencing_token=context.callback.fencing_token,
                declared_authority=declared_authority,
                deadline_at=min(deadline, datetime.fromisoformat(context.reservation.child_deadline_at)))
        return spec, inputs, job_id, owner_principal, runtime_seconds

    async def _admit_execute_project(
        self,
        claim: BoardDispatchClaim,
        *,
        browser_lane: Any | None = None,
        _defer_specialist: bool = False,
    ) -> dict[str, Any]:
        task, attempt = claim.task, claim.attempt
        result: dict[str, Any] = {"admitted": False, "completed": False, "blocked": False}
        if _text(task.capability_id) == "work.research-dossier.v1":
            return await self._admit_execute_research(claim)
        runtime_seconds = await self._effective_runtime(task)
        if _text(task.capability_id) == "browser.public-task.v1":
            max_attempts, max_outstanding_jobs = await self._effective_browser_limits(task)
            return await self._admit_execute_browser(
                claim,
                runtime_seconds=runtime_seconds,
                max_attempts=max_attempts,
                max_outstanding_jobs=max_outstanding_jobs,
                browser_lane=browser_lane,
            )
        if _text(task.capability_id) not in {GOAL_SNAPSHOT_CAPABILITY, "agent.task.v1"}:
            try:
                inputs = _resolve_parse_typed_input(task)
                return await self._admit_execute_direct(claim, inputs, runtime_seconds=runtime_seconds)
            except TypedInputError as exc:
                logger.info("work board adapter %s typed input blocked before admission: %s", task.capability_id, exc.code)
                await self._close_unadmitted_or_block(
                    claim,
                    exc.code,
                    retryable_input=exc.code in _TYPED_INPUT_FAILURE_CODES,
                )
                result["blocked"] = True
                return result
            except Exception as exc:
                logger.info("work board adapter %s blocked before admission: %s", task.capability_id, type(exc).__name__)
                await self._close_unadmitted_or_block(claim, _safe_error_code(exc))
                result["blocked"] = True
                return result
        specialist_context = None
        try:
            if task.capability_id == "agent.task.v1" and task.idempotency_key.startswith("specialist:"):
                from src.workflows.specialist_delegation import specialist_for_task
                async with self.session_provider() as db:
                    specialist_context = await specialist_for_task(db, task)
            spec, inputs, expected_job_id, parent_owner, runtime_seconds = self._build_spec(
                task,
                attempt,
                runtime_seconds=runtime_seconds,
                _specialist_context=specialist_context,
            )
        except TypedInputError as exc:
            await self._close_unadmitted_or_block(
                claim,
                exc.code,
                retryable_input=exc.code in _TYPED_INPUT_FAILURE_CODES,
            )
            result["blocked"] = True
            return result
        except Exception as exc:
            await self._project_blocked(claim, "admission_contract_invalid", str(type(exc).__name__))
            result["blocked"] = True
            return result

        linked_ok = False
        try:
            if specialist_context is not None:
                from src.workflows.specialist_delegation import specialist_admission_check
                admission = await self.jobs.admit_job(spec,
                    admission_authority_check=specialist_admission_check(task, attempt, spec))
            else:
                admission = await self.jobs.admit_job(spec)
            job_id = _text(admission.get("job_id"))
            if job_id != expected_job_id:
                raise DurableJobIdempotencyConflict("board admission returned a mismatched job identity")
            result["admitted"] = True
            async with self.session_provider() as db:
                link_mutation = await self.repository.link_attempt_workflow_run(
                    db,
                    task.task_id,
                    attempt.attempt_id,
                    workflow_run_id=job_id,
                    expected_revision=task.task_revision,
                    board_fence=attempt.fencing_token,
                    lease_owner=self.runner_id,
                    workflow_projection=admission,
                    expected_identity={
                        "owner_principal_id": spec.identity.owner_principal_id,
                        "owner_kind": spec.identity.owner_kind,
                        "service_id": spec.service_id,
                        "goal_id": spec.goal_id,
                        "goal_revision": spec.goal_revision,
                        "operator_session_id": spec.operator_session_id,
                        "session_id": spec.session_id,
                        "capability_id": spec.identity.job_kind,
                        "capability_version": spec.identity.capability_version,
                        "input_digest": _safe_digest(spec.inputs),
                        "authority_digest": _safe_digest(spec.declared_authority),
                        "run_fingerprint": spec.run_fingerprint,
                        "idempotency_scope": spec.identity.idempotency_scope,
                        "idempotency_key": spec.identity.idempotency_key,
                    },
                    actor_principal_id=self.runner_id,
                    actor_session_id=self.runner_session,
                )
            linked_ok = True
            # Linking is a fenced CAS mutation and advances the board task
            # revision.  Continue with the exact post-link snapshots so the
            # worker host carries the revision and immutable attempt link that
            # its native controls will validate.
            linked_task = link_mutation.task
            if getattr(linked_task, "task_id", None):
                task = linked_task
            else:
                # Narrow test doubles and older adapter seams returned only
                # the advanced revision.  Preserve the full pre-link
                # identity while still carrying the CAS result forward.
                task = copy(task)
                task.task_revision = linked_task.task_revision
            linked_attempt = getattr(link_mutation, "attempt", None)
            if linked_attempt is not None and getattr(linked_attempt, "attempt_id", None):
                attempt = linked_attempt
            else:
                attempt = copy(attempt)
                attempt.workflow_run_id = job_id
            board_revision = link_mutation.task.task_revision
            if _defer_specialist:
                if specialist_context is None:
                    raise DurableJobError("Only an original specialist admission may defer execution")
                result["deferred_specialist"] = True
                return result
            queued = await self.jobs.queue_job(
                job_id,
                expected_revision=admission.get("revision"),
            )
            claimed = await self.jobs.claim_job(
                job_id,
                owner=f"{self.runner_id}:{attempt.attempt_id}",
                lease_seconds=runtime_seconds,
                expected_state="queued",
                expected_revision=queued.get("revision"),
                expected_fencing_token=(queued.get("lease") or {}).get("fencing_token"),
            )
            parent_runtime_owner, parent_fence = _lease(claimed)
            if parent_runtime_owner is None or parent_fence is None:
                raise DurableJobError("parent durable job did not return a current lease fence")
            outcome = await self._execute_registered(
                task,
                attempt,
                inputs,
                job_id=job_id,
                parent_runtime_owner=parent_runtime_owner,
                parent_fence=parent_fence,
                runtime_seconds=runtime_seconds,
            )
            if task.capability_id == "agent.task.v1":
                task, attempt, parent_runtime_owner, parent_fence = await self._refresh_general_task_dispatch(task, attempt, job_id)
                board_revision = task.task_revision
            if task.capability_id == "agent.task.v1" and outcome.get("awaiting_approval"):
                projection = await self.jobs.get_job(job_id)
                await self._pause_general_task(task, attempt, projection)
                result["blocked"] = True
                return result
            if outcome.get("native_execution") and not outcome.get("verified") and task.status is WorkBoardStatus.blocked:
                # Native wait already owns the paired blocked state and its
                # original child liability. Generic settlement cannot renew it.
                result["blocked"] = True
                return result
            await self._settle_parent(
                job_id,
                parent_runtime_owner,
                parent_fence,
                outcome,
            )
            projection = await self.jobs.get_job(job_id)
            final_status = _status(projection)
            proof = self._workflow_readback(projection or {}, job_id)
            if outcome.get("verified") and final_status == "succeeded" and proof is not None:
                target_status = WorkBoardStatus.review if task.requires_review else WorkBoardStatus.done
                await self._project(
                    task,
                    attempt,
                    board_revision=board_revision,
                    status=target_status,
                    outcome="verified",
                    proof=proof,
                    result_refs=outcome.get("result_refs"),
                    artifact_refs=outcome.get("artifact_refs"),
                )
                result["completed"] = True
            else:
                raw_reason = (
                    "verified_readback_missing"
                    if outcome.get("verified") and final_status == "succeeded" and proof is None
                    else _text(outcome.get("reason"))
                    or _text(projection.get("failure_reason") if isinstance(projection, Mapping) else "")
                )
                reason = "unknown_effect" if outcome.get("unknown_effect") else _stable_reason_code(raw_reason)
                block_kind = reason
                await self._project(
                    task,
                    attempt,
                    board_revision=board_revision,
                    status=WorkBoardStatus.blocked,
                    outcome=reason,
                    block_kind=block_kind,
                    block_reason=reason,
                    result_refs=outcome.get("result_refs"),
                    artifact_refs=outcome.get("artifact_refs"),
                )
                result["blocked"] = True
        except (DurableJobAdmissionDenied, DurableJobIdempotencyConflict, DurableJobError, BoardError) as exc:
            logger.info("work board task %s blocked: %s", task.task_id, type(exc).__name__)
            if linked_ok:
                reconciled = await self._reconcile_linked_failure(claim, job_id)
                if not reconciled:
                    await self._project_blocked(claim, "unknown_effect", "reconcile_admission_binding")
            else:
                await self._project_blocked(claim, "unknown_effect", "reconcile_admission_binding")
            result["blocked"] = True
        except Exception as exc:
            logger.exception("work board task %s failed", task.task_id)
            if linked_ok:
                reconciled = await self._reconcile_linked_failure(claim, job_id)
                if not reconciled:
                    await self._project_blocked(claim, "unknown_effect", "reconcile_admission_binding")
            else:
                await self._project_blocked(claim, "unknown_effect", "reconcile_admission_binding")
            result["blocked"] = True
        return result

    async def _browser_assert_current(self, **binding: Any) -> bool:
        """Revalidate the board fence while a browser action is in flight."""

        try:
            task_id = _text(binding.get("task_id"))
            attempt_id = _text(binding.get("attempt_id"))
            owner = WorkBoardOwner(
                principal_id=_text(binding.get("owner_principal_id")),
                session_id=_text(binding.get("owner_session_id")),
            )
            expected_revision = int(binding.get("board_task_revision") or 0)
            expected_fence = int(binding.get("board_fencing_token") or 0)
            if not task_id or not attempt_id or expected_revision < 1 or expected_fence < 1:
                return False
            async with self.session_provider() as db:
                task = await self.repository.get_task(db, owner, task_id)
                attempt = (
                    await db.execute(
                        select(WorkBoardAttempt).where(
                            WorkBoardAttempt.task_id == task_id,
                            WorkBoardAttempt.attempt_id == attempt_id,
                        )
                    )
                ).scalar_one_or_none()
                if attempt is None:
                    return False
                observed_at = _utc_datetime(self.now())
                if not (
                    task.status is WorkBoardStatus.running
                    and int(task.task_revision) == expected_revision
                    and int(attempt.fencing_token) == expected_fence
                    and _text(attempt.lease_owner) == self.runner_id
                    and attempt.lease_expires_at is not None
                    and _utc_datetime(attempt.lease_expires_at) > observed_at
                    and attempt.ended_at is None
                    and not attempt.cancel_requested_at
                    and _text(task.input_artifact_id) == _text(binding.get("input_artifact_id"))
                ):
                    return False
                if task.pipeline_operation_id:
                    from src.work_board.pipelines import task_guard
                    try:
                        from src.guardian.opportunity_plans import stage_accepted_plan_task
                        source_witness = await stage_accepted_plan_task(db, task, attempt=attempt)
                        await task_guard(db, task, attempt=attempt, source_witness=source_witness)
                    except BoardError:
                        # This session contains only fence/authority reads and
                        # the guard freeze; normal exit commits that freeze.
                        return False

                elif task.capability_id == "browser.public-task.v1":
                    from src.guardian.opportunity_plans import stage_accepted_plan_task
                    try:
                        await stage_accepted_plan_task(db, task, attempt=attempt)
                    except Exception:
                        return False

                # Procedure-v2 Browser leaves are native children of the
                # running parent board attempt.  Recheck that parent at every
                # transport boundary as well as the child lease: a durable
                # parent row can still be stale relative to a cancelled or
                # superseded Work Board attempt.
                parent_job_id = _text(binding.get("routine_parent_job_id"))
                parent_fence_value = binding.get("routine_parent_fencing_token")
                child_projection = None
                durable_job_id = _text(binding.get("durable_job_id"))
                if durable_job_id:
                    child_projection = await self.jobs.get_job(durable_job_id)
                    child_authority = (
                        _mapping_field(child_projection, "declared_authority")
                    )
                    if not parent_job_id:
                        parent_job_id = _text(child_authority.get("routine_parent_job_id"))
                    if parent_fence_value is None:
                        parent_fence_value = child_authority.get("routine_parent_fencing_token")
                if parent_job_id:
                    try:
                        parent_fence = int(parent_fence_value or 0)
                    except (TypeError, ValueError, OverflowError):
                        return False
                    if parent_fence < 1:
                        return False
                    parent_projection = await self.jobs.get_job(parent_job_id)
                    parent_authority = (
                        _mapping_field(parent_projection, "declared_authority")
                    )
                    parent_lease = (
                        _mapping_field(parent_projection, "lease")
                    )
                    if not isinstance(parent_projection, Mapping):
                        return False
                    if (
                        _text(parent_projection.get("status")) != "running"
                        or int(parent_lease.get("fencing_token") or 0) != parent_fence
                        or _text(parent_authority.get("board_task_id")) == ""
                        or _text(parent_authority.get("board_attempt_id")) == ""
                        or int(parent_authority.get("board_task_revision") or 0) < 1
                        or int(parent_authority.get("board_fencing_token") or 0) < 1
                    ):
                        return False
                    parent_owner_map = (
                        _as_mapping(parent_projection.get("owner"))
                    )
                    parent_owner = WorkBoardOwner(
                        principal_id=_text(parent_owner_map.get("principal_id")),
                        session_id=_text(
                            parent_projection.get("operator_session_id")
                            or parent_projection.get("session_id")
                        ),
                    )
                    if not parent_owner.principal_id or not parent_owner.session_id:
                        return False
                    parent_task = await self.repository.get_task(
                        db,
                        parent_owner,
                        _text(parent_authority.get("board_task_id")),
                    )
                    parent_attempt = (
                        await db.execute(
                            select(WorkBoardAttempt).where(
                                WorkBoardAttempt.task_id == _text(parent_authority.get("board_task_id")),
                                WorkBoardAttempt.attempt_id == _text(parent_authority.get("board_attempt_id")),
                            )
                        )
                    ).scalar_one_or_none()
                    parent_observed_at = _utc_datetime(self.now())
                    if parent_attempt is None or not (
                        parent_task.status is WorkBoardStatus.running
                        # Linking the durable parent run is itself a fenced
                        # board mutation and advances the task revision after
                        # the parent authority snapshot was recorded.  The
                        # live status, attempt fence, lease, and cancellation
                        # checks below remain exact; accept only that known
                        # monotonic revision advance here.
                        and int(parent_task.task_revision) >= int(parent_authority.get("board_task_revision") or 0)
                        and int(parent_attempt.fencing_token) == int(parent_authority.get("board_fencing_token") or 0)
                        and _text(parent_attempt.lease_owner) == self.runner_id
                        and parent_attempt.lease_expires_at is not None
                        and _utc_datetime(parent_attempt.lease_expires_at) > parent_observed_at
                        and parent_attempt.ended_at is None
                        and parent_attempt.cancel_requested_at is None
                        and _text(parent_task.goal_id) == _text(parent_projection.get("goal_id"))
                        and int(parent_task.goal_revision) == int(parent_projection.get("goal_revision") or 0)
                    ):
                        return False

                # A durable board lease is not sufficient authority by
                # itself. Revalidate the authenticated operator session and
                # principal binding at every browser transport boundary so a
                # logout/revocation or owner replacement stops the next
                # request before it can produce an artifact.
                try:
                    operator = await _resolve_authenticate_session(task.owner_session_id, touch=False)
                except AuthFailure:
                    if not (
                        settings.deployment_environment == "test"
                        and settings.operator_auth_allow_unauthenticated_tests
                        and task.owner_session_id == "test-auth-bypass"
                        and task.owner_principal_id == "operator:test-bypass"
                    ):
                        return False
                else:
                    if (
                        _text(getattr(operator, "session_id", None)) != _text(task.owner_session_id)
                        or _text(getattr(getattr(operator, "principal", None), "principal_id", None))
                        != _text(task.owner_principal_id)
                    ):
                        return False

                goal = (
                    await db.execute(
                        select(Goal).where(
                            Goal.id == task.goal_id,
                            Goal.owner_principal_id == task.owner_principal_id,
                            Goal.owner_session_id == task.owner_session_id,
                        )
                    )
                ).scalar_one_or_none()
                goal_status = _text(getattr(goal, "status", None))
                if (
                    goal is None
                    or int(goal.revision or 0) != int(task.goal_revision)
                    # Browser execution is admitted only for an active goal;
                    # a later demotion to draft must revoke the next request
                    # just like any other goal authority change.
                    or goal_status != "active"
                ):
                    return False

                # Resolve the server-owned artifact with its bounded nofollow
                # read and current lifecycle CAS. This checks owner/session,
                # goal/capability binding, expiry, metadata digest, exact
                # bound task and payload SHA-256 without exposing input bytes.
                try:
                    from src.work_board.input_artifacts import resolve_input_artifact_for_task

                    artifact = await resolve_input_artifact_for_task(
                        db,
                        WorkBoardOwner(
                            principal_id=task.owner_principal_id,
                            session_id=task.owner_session_id,
                        ),
                        artifact_id=_text(task.input_artifact_id),
                        goal_id=task.goal_id,
                        goal_revision=task.goal_revision,
                        capability_id=_text(task.capability_id),
                        expected_task_id=task.task_id,
                        now=observed_at,
                    )
                except Exception:
                    return False
                row = artifact.row
                return bool(
                    row.state == "bound"
                    and row.bound_task_id == task.task_id
                    and row.payload_sha256 == _text(task.typed_input_digest)
                    and int(row.size_bytes) <= 64 * 1024
                )
        except Exception:
            return False

    @staticmethod
    def _persisted_browser_identity(task, attempt, inputs, projection):
        """Recompute native identity using its admitted finite limits."""
        authority = projection.get("declared_authority") or {}
        limits = authority.get("limits") or {}
        runtime, attempts, outstanding = (limits.get("runtime_seconds"), limits.get("max_attempts"), limits.get("max_outstanding_jobs"))
        if type(runtime) is not int or not 1 <= runtime <= 180 or type(attempts) is not int or not 1 <= attempts <= 2 or type(outstanding) is not int or not 1 <= outstanding <= 16 or (task.pipeline_operation_id and outstanding != 1):
            raise DurableJobIdempotencyConflict("native browser admitted limits invalid")
        immutable = copy(task)
        immutable.task_revision = int(attempt.task_revision_at_claim) + 1
        expected = _dispatcher_cls()._browser_expected_identity(immutable, attempt, inputs, projection,
            runtime, max_attempts=attempts, max_outstanding_jobs=outstanding)
        if any(projection.get(key) != expected[key] for key in ("input_digest", "authority_digest", "run_fingerprint")):
            raise DurableJobIdempotencyConflict("native browser admitted digest changed")
        return expected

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
        """Derive the runner's immutable root identity from board state."""

        from src.browser.task_runner import (
            BROWSER_TASK_CAPABILITY_ID,
            BROWSER_TASK_CAPABILITY_VERSION,
            BrowserTaskInput,
            _browser_input_digests,
        )

        model = BrowserTaskInput.model_validate(dict(inputs))
        task_id = _text(task.task_id)
        attempt_id = _text(attempt.attempt_id)
        job_id = _text(durable_job_id) or f"browser-task:{task_id}:{attempt_id}"
        model_json = model.model_dump(mode="json", exclude_none=True)
        input_envelope_digest, input_model_digest, action_consent_digest = _browser_input_digests(model)
        safe_inputs = {
            "task_id": task_id,
            "attempt_id": attempt_id,
            "capability_id": BROWSER_TASK_CAPABILITY_ID,
            "input_artifact_id": _text(task.input_artifact_id),
            "input_artifact_digest": _text(task.typed_input_digest) or None,
            "browser_input": model_json,
            "input_digest": input_model_digest,
            "action_consent_digest": action_consent_digest,
        }
        authority = {
            "principal": "service:browser-task",
            "owner_kind": "service",
            "service_id": "service:browser-task",
            "operator_owner_principal_id": task.owner_principal_id,
            "operator_owner_session_id": task.owner_session_id,
            "goal_owner_principal_id": task.owner_principal_id,
            "goal_owner_session_id": task.owner_session_id,
            "goal_id": task.goal_id,
            "goal_revision": task.goal_revision,
            "board_task_revision": int(task.task_revision),
            "board_fencing_token": int(attempt.fencing_token),
            "priority": int(task.priority),
            "action_count": len(model.actions),
            "input_artifact_id": _text(task.input_artifact_id),
            "input_artifact_digest": _text(task.typed_input_digest) or None,
            "input_envelope_digest": input_envelope_digest,
            "browser_input_digest": input_model_digest,
            "action_consent_digest": action_consent_digest,
            "capability_id": BROWSER_TASK_CAPABILITY_ID,
            "capability_version": BROWSER_TASK_CAPABILITY_VERSION,
            "finite_authority": True,
            "budget_microusd": 0,
            "permissions": ["public_https_get_head", "workspace_artifact_write"],
            "limits": {
                "runtime_seconds": max(1, min(int(runtime_seconds), 180)),
                "max_attempts": max(1, min(int(max_attempts), MAX_ATTEMPTS_PER_TASK)),
                "max_outstanding_jobs": max(1, int(max_outstanding_jobs)),
                "max_extract_bytes": 65_536,
            },
        }
        if routine_parent_job_id:
            authority["routine_parent_job_id"] = routine_parent_job_id
            authority["routine_parent_fencing_token"] = int(routine_parent_fencing_token or 0)
            authority["routine_step_id"] = routine_step_id
            # These parent-owned fields make the native child admission
            # budget exemption auditable and prevent a scalar parent marker
            # from being reused across a different goal/session.
            authority["routine_parent_goal_id"] = task.goal_id
            authority["routine_parent_goal_revision"] = int(task.goal_revision)
            authority["routine_parent_owner_principal_id"] = task.owner_principal_id
            authority["routine_parent_owner_session_id"] = task.owner_session_id
        owner = _as_mapping(projection.get("owner"))
        projected_authority = _as_mapping(projection.get("declared_authority"))
        if (
            _text(projection.get("job_id") or projection.get("run_identity")) != job_id
            or _text(projection.get("job_kind")) != "browser_public_task"
            or _text(projection.get("capability_version")) != BROWSER_TASK_CAPABILITY_VERSION
            or _text(owner.get("kind")) != "service"
            or _text(owner.get("principal_id")) != "service:browser-task"
            or _text(owner.get("service_id")) != "service:browser-task"
            or _text(projection.get("session_id")) != _text(task.owner_session_id)
            or _text(projection.get("operator_session_id")) != _text(task.owner_session_id)
            or _text(projection.get("goal_id")) != _text(task.goal_id)
            or int(projection.get("goal_revision") or 0) != int(task.goal_revision)
            or _text(projected_authority.get("capability_id")) != BROWSER_TASK_CAPABILITY_ID
            or _text(projected_authority.get("input_artifact_id")) != _text(task.input_artifact_id)
            or _text(projected_authority.get("goal_owner_principal_id")) != _text(task.owner_principal_id)
            or _text(projected_authority.get("goal_owner_session_id")) != _text(task.owner_session_id)
            or _text(projected_authority.get("operator_owner_principal_id")) != _text(task.owner_principal_id)
            or _text(projected_authority.get("operator_owner_session_id")) != _text(task.owner_session_id)
            or projected_authority.get("goal_id") != task.goal_id
            or projected_authority.get("goal_revision") != task.goal_revision
            or projected_authority.get("board_task_revision") != int(task.task_revision)
            or projected_authority.get("board_fencing_token") != int(attempt.fencing_token)
            or _text(projected_authority.get("input_artifact_digest")) != _text(task.typed_input_digest)
            or projected_authority.get("input_envelope_digest") != input_envelope_digest
            or projected_authority.get("browser_input_digest") != input_model_digest
            or projected_authority.get("action_consent_digest") != action_consent_digest
            or projected_authority.get("action_count") != len(model.actions)
            or _text(projected_authority.get("capability_version")) != BROWSER_TASK_CAPABILITY_VERSION
            or projected_authority.get("priority") != int(task.priority)
        ):
            raise DurableJobIdempotencyConflict("browser durable admission does not match the board attempt")
        projected_limits = projected_authority.get("limits")
        if not isinstance(projected_limits, Mapping):
            raise DurableJobIdempotencyConflict("browser durable admission has no effective limit binding")
        if (
            int(projected_limits.get("max_attempts") or 0)
            != max(1, min(int(max_attempts), MAX_ATTEMPTS_PER_TASK))
            or int(projected_limits.get("max_outstanding_jobs") or 0)
            != max(1, int(max_outstanding_jobs))
            or int(projected_limits.get("runtime_seconds") or 0)
            != max(1, min(int(runtime_seconds), 180))
        ):
            raise DurableJobIdempotencyConflict("browser durable admission effective limits changed")
        return {
            "owner_principal_id": "service:browser-task",
            "owner_kind": "service",
            "service_id": "service:browser-task",
            "job_id": job_id,
            "job_kind": "browser_public_task",
            "goal_id": task.goal_id,
            "goal_revision": task.goal_revision,
            "operator_session_id": task.owner_session_id,
            "session_id": task.owner_session_id,
            "capability_id": BROWSER_TASK_CAPABILITY_ID,
            "capability_version": BROWSER_TASK_CAPABILITY_VERSION,
            "idempotency_scope": "work-board-attempt",
            "idempotency_key": f"{task.task_id}:{attempt.attempt_id}",
            "input_digest": _safe_digest(safe_inputs),
            "authority_digest": _safe_digest(authority),
            "run_fingerprint": _safe_digest(safe_inputs),
        }

    async def _admit_execute_browser(
        self,
        claim: BoardDispatchClaim,
        *,
        runtime_seconds: int,
        max_attempts: int = MAX_ATTEMPTS_PER_TASK,
        max_outstanding_jobs: int = 1,
        browser_lane: Any | None = None,
    ) -> dict[str, Any]:
        """Admit and execute one public browser task through the runner."""

        task, attempt = claim.task, claim.attempt
        result: dict[str, Any] = {"admitted": False, "completed": False, "blocked": False}
        owned_lane = browser_lane
        execution_started = False
        cleanup_verified = False
        cleanup_status = "not_needed"
        job_id = ""
        active_claim = claim
        if owned_lane is None:
            from src.browser.task_lane import try_acquire_browser_task_lane

            owned_lane = try_acquire_browser_task_lane(settings.workspace_dir)
            if owned_lane is None:
                await self._close_unadmitted_or_block(claim, "browser_slot_busy", retryable_input=True)
                result["blocked"] = True
                return result
        try:
            from src.browser.task_runner import BrowserTaskRunner

            inputs = _resolve_parse_typed_input(task)
            runner = BrowserTaskRunner(
                jobs=self.jobs,
                runtime_controls=self._browser_assert_current,
                workspace_root=settings.workspace_dir,
            )
            admission = await runner.run(
                task_id=task.task_id,
                attempt_id=attempt.attempt_id,
                owner_principal_id=task.owner_principal_id,
                owner_session_id=task.owner_session_id,
                goal_id=task.goal_id,
                goal_revision=task.goal_revision,
                board_task_revision=task.task_revision,
                board_fencing_token=attempt.fencing_token,
                task_priority=int(task.priority),
                input_artifact_id=_text(task.input_artifact_id),
                input_artifact_digest=_text(task.typed_input_digest) or None,
                inputs=inputs,
                runtime_seconds=runtime_seconds,
                effective_max_attempts=max_attempts,
                effective_max_outstanding_jobs=max_outstanding_jobs,
                admission_only=True,
            )
            admitted_job_id = self._adapter_job_id(admission)
            if _status(admission) != "admitted" or not admitted_job_id:
                if admitted_job_id and isinstance(await self.jobs.get_job(admitted_job_id), Mapping):
                    await self._project_blocked(claim, "unknown_effect", "reconcile_admission_binding")
                else:
                    await self._close_unadmitted_or_block(
                        claim,
                        _text(admission.get("reason_code")) or "browser_policy_blocked",
                        retryable_input=True,
                    )
                result["blocked"] = True
                return result
            job_id = admitted_job_id
            projection = await self.jobs.get_job(job_id)
            if not isinstance(projection, Mapping):
                raise DurableJobError("browser durable admission projection missing")
            expected = self._browser_expected_identity(
                task,
                attempt,
                inputs,
                projection,
                runtime_seconds,
                max_attempts=max_attempts,
                max_outstanding_jobs=max_outstanding_jobs,
            )
            linked = await self._link_browser_attempt(claim, job_id, projection, expected)
            result["admitted"] = True
            linked_task = linked.task
            linked_attempt = linked.attempt
            active_claim = BoardDispatchClaim(linked_task, linked_attempt, claim.event)
            execution_started = True
            current_worker = asyncio.current_task()
            if current_worker is not None:
                self._active_worker_tasks[(task.task_id, attempt.attempt_id)] = current_worker
            execution = await runner.run(
                task_id=linked_task.task_id,
                attempt_id=linked_attempt.attempt_id,
                owner_principal_id=linked_task.owner_principal_id,
                owner_session_id=linked_task.owner_session_id,
                goal_id=linked_task.goal_id,
                goal_revision=linked_task.goal_revision,
                board_task_revision=linked_task.task_revision,
                board_fencing_token=linked_attempt.fencing_token,
                admission_board_task_revision=int(task.task_revision),
                task_priority=int(task.priority),
                input_artifact_id=_text(linked_task.input_artifact_id),
                input_artifact_digest=_text(linked_task.typed_input_digest) or None,
                inputs=inputs,
                runtime_seconds=runtime_seconds,
                effective_max_attempts=max_attempts,
                effective_max_outstanding_jobs=max_outstanding_jobs,
                admission_only=False,
                durable_job_id=job_id,
            )
            cleanup_status = _text(execution.get("cleanup_status")) or "cleanup_unknown"
            self._active_worker_tasks.pop((task.task_id, attempt.attempt_id), None)
            cleanup_verified = cleanup_status in {"cleanup_verified", "not_needed"}
            latest = await self.jobs.get_job(job_id)
            if not isinstance(latest, Mapping):
                raise DurableJobError("browser durable execution projection missing")
            # The runner's result field is not independent evidence. The
            # dispatcher requires the typed durable cleanup effect as well,
            # otherwise a malformed success receipt could settle the board
            # while the browser context remains unknown.
            if cleanup_verified and not _browser_cleanup_receipt_proven(latest):
                cleanup_status = "cleanup_unknown"
                cleanup_verified = False
            proof = self._direct_readback(execution, latest, job_id)
            if proof is not None and _status(execution) == "succeeded" and cleanup_verified:
                from src.work_board.input_artifacts import consume_input_artifact, resolve_input_artifact_for_task

                async with self.session_provider() as db:
                    resolved = await resolve_input_artifact_for_task(
                        db,
                        WorkBoardOwner(
                            principal_id=linked_task.owner_principal_id,
                            session_id=linked_task.owner_session_id,
                        ),
                        artifact_id=_text(linked_task.input_artifact_id),
                        goal_id=linked_task.goal_id,
                        goal_revision=linked_task.goal_revision,
                        capability_id=_text(linked_task.capability_id),
                        expected_task_id=linked_task.task_id,
                    )
                    if resolved.row.bound_task_revision is None:
                        raise BoardError("input_artifact_task_conflict", "The browser input artifact binding is incomplete")
                    await consume_input_artifact(
                        db,
                        WorkBoardOwner(
                            principal_id=linked_task.owner_principal_id,
                            session_id=linked_task.owner_session_id,
                        ),
                        task_id=linked_task.task_id,
                        task_revision=int(resolved.row.bound_task_revision),
                        artifact_id=resolved.row.artifact_id,
                    )
                artifact_ref = _text(execution.get("artifact_ref"))
                artifact_sha256 = _text(execution.get("artifact_sha256")).lower()
                readback_id = _text(execution.get("readback_id"))
                verified_artifact = _browser_verified_artifact_reference(
                    latest,
                    job_id=job_id,
                    file_path=artifact_ref,
                    content_sha256=artifact_sha256,
                    readback_id=readback_id,
                )
                artifact_refs = [verified_artifact] if verified_artifact is not None else []
                await self._project(
                    linked_task,
                    linked_attempt,
                    board_revision=linked_task.task_revision,
                    status=WorkBoardStatus.review if linked_task.requires_review else WorkBoardStatus.done,
                    outcome="verified",
                    proof=proof,
                    result_refs=[{"job_id": job_id, "workflow_run_id": job_id, "status": "succeeded", "verified": True}],
                    artifact_refs=artifact_refs,
                )
                result["completed"] = True
            else:
                raw_reason = _text(execution.get("reason_code")) or _text(latest.get("failure_reason")) or "browser_runtime_unavailable"
                cleanup_required = cleanup_status == "cleanup_unknown"
                if cleanup_required:
                    raw_reason = "browser_cleanup_required"
                unknown = (
                    cleanup_required
                    or _status(execution) == "unknown_external_effect"
                    or _status(latest) in UNCERTAIN_EXTERNAL_EFFECT_STATUSES
                )
                await self._project(
                    linked_task,
                    linked_attempt,
                    board_revision=linked_task.task_revision,
                    status=WorkBoardStatus.blocked,
                    outcome="unknown_effect" if unknown else _stable_reason_code(raw_reason, fallback="capability"),
                    block_kind="unknown_effect" if unknown else "capability",
                    block_reason=(
                        "browser_cleanup_required"
                        if cleanup_required
                        else ("reconcile_admission_binding" if unknown else _stable_reason_code(raw_reason, fallback="capability"))
                    ),
                    result_refs=[{"job_id": job_id, "workflow_run_id": job_id, "status": "unknown" if unknown else "blocked", "reason_code": raw_reason}],
                )
                result["blocked"] = True
        except TypedInputError as exc:
            await self._close_unadmitted_or_block(active_claim, exc.code, retryable_input=True)
            result["blocked"] = True
        except Exception as exc:
            logger.info("browser task %s requires reconciliation: %s", task.task_id, type(exc).__name__)
            await self._project_blocked(active_claim, "unknown_effect", "reconcile_admission_binding")
            result["blocked"] = True
        finally:
            self._active_worker_tasks.pop((task.task_id, attempt.attempt_id), None)
            if owned_lane is not None:
                if execution_started and not cleanup_verified:
                    owned_lane.quarantine(job_id or f"browser-task:{task.task_id}")
                else:
                    owned_lane.release()
        return result

    async def _link_browser_attempt(
        self,
        claim: BoardDispatchClaim,
        job_id: str,
        projection: Mapping[str, Any],
        expected: Mapping[str, Any],
    ) -> BoardAttemptProjection:
        task, attempt = claim.task, claim.attempt
        async with self.session_provider() as db:
            return await self.repository.link_attempt_workflow_run(
                db,
                task.task_id,
                attempt.attempt_id,
                workflow_run_id=job_id,
                expected_revision=task.task_revision,
                board_fence=attempt.fencing_token,
                lease_owner=attempt.lease_owner or self.runner_id,
                workflow_projection=projection,
                expected_identity=expected,
                actor_principal_id=self.runner_id,
                actor_session_id=self.runner_session,
            )

    async def _complete_research_projection(self, parent_id, completed):
        from src.work_board.research_artifacts import read
        projection = await self.jobs.get_job(parent_id)
        artifact = completed["dossier"]
        read(artifact["file_path"], artifact["content_sha256"])
        filtered = {**projection, "effects": [item for item in projection["effects"]
            if item.get("target_path") == artifact["file_path"] and item.get("content_sha256") == artifact["content_sha256"]]}
        proof = self._workflow_readback(filtered, parent_id)
        if proof is None:
            raise DurableJobError("research_actual_dossier_readback_required")
        async with self.session_provider() as db:
            task = await db.scalar(select(WorkBoardTask).where(WorkBoardTask.task_id == completed["task_id"]))
            attempt = await db.scalar(select(WorkBoardAttempt).where(WorkBoardAttempt.attempt_id == completed["attempt_id"]))
        await self._project(task, attempt, board_revision=completed["task_revision"],
            status=WorkBoardStatus.review if task.requires_review else WorkBoardStatus.done,
            outcome="succeeded", proof=proof,
            result_refs=[{**proof, "learning": "no_learning", "target_path": artifact["file_path"]}],
            artifact_refs=projection["artifacts"])

    async def recover_research(self, owner, task_id, request):
        _resolve_require_dispatch_active()
        from src.work_board.research_control import bound, reserve_recovery
        from src.workflows.research_coordinator import continue_parent, freeze_quiescent
        async with self.session_provider() as db:
            task, attempt, parent = await bound(db, owner, task_id)
            key = (task.task_id, attempt.attempt_id)
            parent_id = parent.run_identity
        active = self._active_worker_tasks.get(key)
        if active is not None and not active.done():
            return {"in_progress": True, "completed": False}
        reservation = await reserve_recovery(self.jobs, owner, task_id, request)
        phase_binding = reservation["binding"]
        if phase_binding is None:
            return {"replayed": True, "completed": reservation["completed"]}
        # No await separates the second local check from registration. The
        # durable phase generation still fences other processes/coordinators.
        active = self._active_worker_tasks.get(key)
        if active is not None and not active.done():
            return {"in_progress": True, "completed": False}
        current_worker = asyncio.current_task()
        if current_worker is not None:
            self._active_worker_tasks[key] = current_worker
        try:
            completed = await continue_parent(self.jobs, parent_id=parent_id, owner=self.runner_id,
                phase_binding=phase_binding)
            await self._complete_research_projection(parent_id, completed)
            return {"completed": True, "replayed": reservation["replayed"]}
        except BaseException:
            current = await self.jobs.get_job(parent_id)
            await asyncio.shield(freeze_quiescent(self.jobs, parent_id=parent_id, owner=self.runner_id,
                phase_binding=phase_binding, expected_parent_revision=current["revision"],
                reason="research_execution_requires_recovery"))
            return {"completed": False, "blocked": True}
        finally:
            if self._active_worker_tasks.get(key) is asyncio.current_task():
                self._active_worker_tasks.pop(key, None)

    async def cancel_research(self, owner, task_id, request):
        from src.work_board.research_control import request_cancel, finish_cancel
        reserved = await request_cancel(self.jobs, owner, task_id, request)
        worker = self._active_worker_tasks.get((task_id, reserved["attempt_id"]))
        if worker is not None and not worker.done():
            worker.cancel()
            try:
                await get_clock().wait_for(asyncio.shield(worker), timeout=_resolve_research_cancel_wait_seconds())
            except asyncio.TimeoutError:
                return {"completed": False, "cancellation_pending": True, "reason": "actual_worker_completion_required"}
            except asyncio.CancelledError:
                if not worker.done():
                    raise
        return await finish_cancel(self.jobs, owner, task_id, request)

    async def _admit_execute_research(self, claim: BoardDispatchClaim, *, runtime_seconds: int | None = None) -> dict[str, Any]:
        """Admit the fixed native root before any source or model operation."""
        from src.work_board.research_parent import spec_for, expected_identity
        from src.workflows.research_coordinator import start_parent, continue_parent, freeze_quiescent
        from src.workflows.research_native import checkpoint
        from src.work_board.research_artifacts import read
        task, attempt = claim.task, claim.attempt
        inputs = _resolve_parse_typed_input(task)
        original = await self._original_research_admission(task, attempt=attempt)
        if original is not None:
            projection, expected = original
            parent_id = projection["job_id"]
            if checkpoint(projection, "research:creation") is not None:
                # Existing materialized work stays on its explicit operator
                # recovery path; no new queue/claim/window/provider operation.
                if projection["status"] == "succeeded":
                    async with self.session_provider() as db:
                        from src.work_board.research_readback import verified_dossier
                        run = await self.jobs._fetch(db, parent_id)
                        await verified_dossier(db, task, attempt, run)
                    return {"admitted": True, "completed": True, "blocked": False}
                return {"admitted": True, "completed": False, "blocked": True}
        else:
            from src.model_fabric.near_tee_vertical import vertical_route_block
            if route_block := vertical_route_block("readonly_research_child"):
                # ADR-035 claim-time gate (the route can change after
                # preflight): no native root, source read or contact.
                await self._close_unadmitted_or_block(claim, route_block, retryable_input=True)
                return {"admitted": False, "completed": False, "blocked": True}
            from src.work_board.research_parent import stage_native_projection
            strategy = await self._research_strategy(task)
            if runtime_seconds is None:
                runtime_seconds = min(300, await self._effective_runtime(task))
            deadline = _utc_datetime(cast(datetime, attempt.started_at)) + timedelta(seconds=runtime_seconds)
            spec = spec_for(task, attempt, inputs, deadline=deadline, strategy=strategy)
            async with self.session_provider() as strategy_db:
                original_projection = await stage_native_projection(strategy_db, spec,
                    task=task, attempt=attempt, inputs=inputs)
            projection = await self.jobs.admit_job(spec, native_research_projection=original_projection)
            expected = expected_identity(task, attempt, spec)
            parent_id = spec.identity.job_id
        async with self.session_provider() as db:
            linked = await self.repository.link_attempt_workflow_run(db, task.task_id, attempt.attempt_id,
                workflow_run_id=parent_id, expected_revision=task.task_revision,
                board_fence=attempt.fencing_token, lease_owner=self.runner_id,
                workflow_projection=projection, expected_identity=expected,
                actor_principal_id=self.runner_id, actor_session_id=self.runner_session)
        task, attempt = linked.task, linked.attempt
        key = (task.task_id, attempt.attempt_id)
        current_worker = asyncio.current_task()
        if current_worker is not None:
            self._active_worker_tasks[key] = current_worker
        phase_binding = {}
        try:
            await self.jobs.queue_job(parent_id)
            parent = await self.jobs.claim_job(parent_id, owner=self.runner_id, lease_seconds=30)
            _creation, phase_binding = await start_parent(self.jobs, parent_id=parent_id, owner=self.runner_id,
                board_task=task, board_attempt=attempt, inputs=inputs)
            completed = await continue_parent(self.jobs, parent_id=parent_id, owner=self.runner_id,
                phase_binding=phase_binding)
            await self._complete_research_projection(parent_id, completed)
            return {"admitted": True, "completed": True, "blocked": False}
        except BaseException as error:
            # The awaited finite worker group has returned before this writer
            # freezes unfinished rows. No cancellation success is claimed.
            import traceback
            frames = [(Path(frame.filename).name, frame.lineno, frame.name)
                for frame in traceback.extract_tb(error.__traceback__)[-8:]]
            logger.warning("research bounded execution blocked: code=%s frames=%s", _safe_error_code(error), frames)
            parent = await self.jobs.get_job(parent_id)
            if checkpoint(parent, "research:creation") is not None:
                await asyncio.shield(freeze_quiescent(self.jobs, parent_id=parent_id,
                    owner=self.runner_id, phase_binding=phase_binding, expected_parent_revision=parent["revision"],
                    reason="research_execution_requires_recovery"))
            else:
                await self._project_blocked(claim, "unknown_effect", "research_admission_requires_recovery")
            return {"admitted": True, "completed": False, "blocked": True}
        finally:
            self._active_worker_tasks.pop(key, None)

    async def _original_research_admission(self, task, *, attempt=None):
        """Lookup the original fixed identity before any mutable resolver/runtime."""
        from src.work_board.research_parent import job_id, canonical_time
        from src.work_board.research_readback import binds, original_admission_current, original_group_binds
        from src.workflows.research_native import checkpoint
        from src.workflows.research_guard import assert_research_operator_session
        from src.workflows.job_runtime import _serialize, _assert_canonical_goal_fence
        async with self.session_provider() as db:
            latest = await db.scalar(select(WorkBoardAttempt).where(WorkBoardAttempt.task_id == task.task_id)
                .order_by(WorkBoardAttempt.created_at.desc(), WorkBoardAttempt.attempt_id.desc()).limit(1))
            if latest is None:
                return None
            canonical_task = await db.scalar(select(WorkBoardTask).where(WorkBoardTask.task_id == task.task_id))
            if canonical_task is None or any(getattr(canonical_task, field) != getattr(task, field) for field in (
                "owner_principal_id", "owner_session_id", "goal_id", "goal_revision", "capability_id",
                "typed_input_digest", "typed_input_ref", "input_artifact_id")):
                raise BoardError("research_binding_unavailable", "Original research Task/input changed", status_code=409)
            selected = attempt or latest
            if selected.attempt_id != latest.attempt_id:
                raise BoardError("research_binding_unavailable", "Original research attempt changed", status_code=409)
            run = await db.scalar(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id(task, selected)))
            if run is None:
                if selected.workflow_run_id:
                    raise BoardError("research_binding_unavailable", "Original research row is missing", status_code=409)
                return None
            try:
                if (canonical_time(selected.started_at) != canonical_time(latest.started_at)
                    or not binds(task, latest, run, typed_inputs=_resolve_parse_typed_input(task), allow_unlinked_admission=True)):
                    raise ValueError("original research identity changed")
                await original_admission_current(db, task, latest, run)
                await assert_research_operator_session(db, run, now=_utc_datetime(self.now()))
                await _assert_canonical_goal_fence(db, goal_id=run.goal_id, goal_revision=run.goal_revision,
                    owner_kind=run.owner_kind, owner_principal_id=run.owner_principal_id,
                    session_id=run.session_id, authority=run.declared_authority_json)
                from src.model_fabric.near_tee_vertical import vertical_inference_policy
                authority = json.loads(run.declared_authority_json)
                if authority["model_policy_digest"] != vertical_inference_policy("readonly_research_child")[1]:
                    raise ValueError("original research model policy changed")
                projection = _serialize(run)
                if checkpoint(projection, "research:creation") is not None:
                    await original_group_binds(db, run, typed_inputs=_resolve_parse_typed_input(task))
                else:
                    if (run.status not in {"accepted", "queued"} or run.attempt_count != 0 or run.fencing_token != 0
                        or run.lease_owner or run.lease_expires_at or latest.ended_at or latest.cancel_requested_at
                        or json.loads(run.effect_receipts_json) != [] or json.loads(run.artifact_receipts_json) != []
                        or await db.scalar(select(WorkflowRunState.id).where(WorkflowRunState.parent_job_id == run.run_identity).limit(1))):
                        raise ValueError("research admitted parent is not originally unclaimed")
                    from src.work_board.research_parent import utc_time
                    if utc_time(run.deadline_at) <= _utc_datetime(self.now()):
                        raise ValueError("original research cutoff expired")
                expected = {"job_id": run.run_identity, "job_kind": run.job_kind,
                    "owner_kind": run.owner_kind, "owner_principal_id": run.owner_principal_id,
                    "session_id": run.session_id, "operator_session_id": run.operator_session_id,
                    "capability_id": "work.research-dossier.v1", "capability_version": run.capability_version,
                    "goal_id": run.goal_id, "goal_revision": run.goal_revision,
                    "input_digest": run.input_digest, "authority_digest": run.authority_digest,
                    "run_fingerprint": run.run_fingerprint, "idempotency_scope": run.idempotency_scope,
                    "idempotency_key": run.idempotency_key}
                return projection, expected
            except (ValueError, TypeError, KeyError, OSError) as error:
                raise BoardError("research_binding_unavailable", "The original research admission requires reconciliation", status_code=409) from error

    async def _research_strategy(self, task):
        from src.work_board.contracts import TaskStrategyBinding
        import inspect
        original = await self._original_research_admission(task)
        if original is not None:
            binding = TaskStrategyBinding.model_validate(original[0]["declared_authority"]["task_strategy_binding"])
            from src.work_board.research_parent import secret_safe_strategy_projection
            async with self.session_provider() as db:
                await secret_safe_strategy_projection(db, binding)
            return binding
        binding = TaskStrategyBinding(status="none", reason="baseline")
        if self.strategy_resolver is not None:
            binding = self.strategy_resolver.resolve(WorkBoardOwner(
                principal_id=task.owner_principal_id, session_id=task.owner_session_id),
                task.goal_id, "work.research-dossier.v1")
            if inspect.isawaitable(binding):
                binding = await binding
            original_binding = binding
            binding = TaskStrategyBinding.model_validate(binding)
        else:
            original_binding = binding
        if binding.status == "blocked":
            raise BoardError("task_strategy_blocked", binding.reason, status_code=409)
        from src.work_board.research_parent import secret_safe_strategy_projection
        async with self.session_provider() as db:
            await secret_safe_strategy_projection(db, original_binding)
        return binding

    async def _admit_execute_direct(
        self,
        claim: BoardDispatchClaim,
        inputs: Mapping[str, Any],
        *,
        runtime_seconds: int,
    ) -> dict[str, Any]:
        """Run one existing capability service with its canonical root identity.

        The board claim is persisted before this method is entered.  Each
        adapter owns its historical root and performs its own durable admission;
        the common ``work-board-attempt`` binding makes a restart lookup safe.
        """

        task, attempt = claim.task, claim.attempt
        result: dict[str, Any] = {"admitted": False, "completed": False, "blocked": False}
        adapter_result: Mapping[str, Any] = {}
        expected: dict[str, Any] | None = None
        adapter_error: Exception | None = None
        lookup_error: Exception | None = None
        linked_ok = False
        try:
            adapter_result, admitted_projection, expected = await self._canonical_direct_admission(
                task,
                attempt,
                inputs,
                runtime_seconds=runtime_seconds,
            )
            job_id = _text(expected.get("job_id"))
            projection = admitted_projection
        except BoardError as exc:
            if exc.extra.get("route_block"):
                # ADR-035: no usable model route; nothing was admitted. Close
                # the claim with the stable code as the operator-visible reason.
                await self._close_unadmitted_or_block(claim, exc.code, retryable_input=True)
                result["blocked"] = True
                return result
            if _text(task.capability_id) == "calendar.meeting-prep.v1" and exc.code in {
                "calendar_model_route_unavailable",
                "calendar_binding_unavailable",
        "calendar_revision_stale",
        "calendar_reconciliation_required",
            }:
                await self._close_unadmitted_or_block(claim, exc.code, retryable_input=True)
                result["blocked"] = True
                return result
            if exc.code == "external_mutation_grant_required":
                await self._close_unadmitted_or_block(
                    claim,
                    exc.code,
                    retryable_input=True,
                )
                result["blocked"] = True
                return result
            # A service may fail after durable admission but before returning
            # its receipt.  Resolve the exact common binding before deciding
            # whether this claim can be discarded.
            adapter_error = exc
            adapter_result = {"status": "blocked", "reason_code": _stable_reason_code(exc.code)}
            try:
                looked_up_job_id = await self._lookup_direct_job_id(task, attempt, inputs)
                if not looked_up_job_id:
                    raise DurableJobError("durable_run_projection_missing")
                job_id = looked_up_job_id
                projection = await self.jobs.get_job(job_id)
                if not isinstance(projection, Mapping):
                    raise DurableJobError("durable_run_projection_missing")
                expected = self._canonical_identity_from_projection(
                    task,
                    attempt,
                    inputs,
                    projection,
                )
            except Exception as lookup_exc:
                lookup_error = lookup_exc
                job_id = None
                projection = None
        except Exception as exc:
            seam_code = _google_seam_refusal_code(exc)
            if seam_code is not None and _google_source_seam(_text(task.capability_id)) is not None:
                # #1367/#1385: the mail or calendar seam refused inside the job's
                # admission insert, which rolled back: no durable root, lease or
                # budget exists. The pending claim is discarded as proved absent
                # and the task is blocked with the seam's stable code (retryable).
                await self._close_unadmitted_or_block(claim, seam_code, retryable_input=True)
                result["blocked"] = True
                return result
            if (isinstance(exc, DurableJobAdmissionDenied) and exc.reason == "goal_budget_outstanding_limit"
                    and _text(task.capability_id) in _BOARD_DRAFT_CAPABILITIES):
                # The Goal is full: the admission insert was refused, so no run exists and a retry is safe.
                await self._close_unadmitted_or_block(claim, exc.reason, retryable_input=True)
                result["blocked"] = True
                return result
            # A service may fail after durable admission but before returning
            # its receipt.  Resolve the exact common binding before deciding
            # whether this claim can be discarded.
            adapter_error = exc
            adapter_result = {"status": "blocked", "reason_code": _stable_reason_code(_safe_error_code(exc))}
            try:
                looked_up_job_id = await self._lookup_direct_job_id(task, attempt, inputs)
                if not looked_up_job_id:
                    raise DurableJobError("durable_run_projection_missing")
                job_id = looked_up_job_id
                projection = await self.jobs.get_job(job_id)
                if not isinstance(projection, Mapping):
                    raise DurableJobError("durable_run_projection_missing")
                expected = self._canonical_identity_from_projection(
                    task,
                    attempt,
                    inputs,
                    projection,
                )
            except Exception as lookup_exc:
                lookup_error = lookup_exc
                job_id = None
                projection = None
        if not job_id:
            # A binding lookup failure is not evidence that admission never
            # happened.  Keep the claim for typed reconciliation instead of
            # deleting an attempt that may own an external effect.
            if claim is None:
                if adapter_error is not None:
                    raise adapter_error
                raise DurableJobError("binding_lookup_failed")
            logger.info(
                "work board direct adapter %s binding lookup requires reconciliation: %s",
                task.task_id,
                type(lookup_error or adapter_error or DurableJobError("binding_lookup_failed")).__name__,
            )
            await self._project_blocked(claim, "unknown_effect", "reconcile_admission_binding")
            result["blocked"] = True
            return result
        if not isinstance(projection, Mapping) or expected is None:
            await self._project_blocked(claim, "unknown_effect", "durable_run_projection_missing")
            result["blocked"] = True
            return result
        result["admitted"] = True
        try:
            async with self.session_provider() as db:
                linked = await self.repository.link_attempt_workflow_run(
                    db,
                    task.task_id,
                    attempt.attempt_id,
                    workflow_run_id=job_id,
                    expected_revision=task.task_revision,
                    board_fence=attempt.fencing_token,
                    lease_owner=self.runner_id,
                    workflow_projection=projection,
                    expected_identity=expected,
                    actor_principal_id=self.runner_id,
                    actor_session_id=self.runner_session,
                )
            linked_ok = True
            # The link increments task_revision.  Use the returned current
            # task/attempt for any adapter work or later board projection.
            linked_task = linked.task
            if getattr(linked_task, "task_id", None):
                task = linked_task
            else:
                task = copy(task)
                task.task_revision = linked_task.task_revision
            linked_attempt = getattr(linked, "attempt", None)
            if linked_attempt is not None and getattr(linked_attempt, "attempt_id", None):
                attempt = linked_attempt
            else:
                attempt = copy(attempt)
                attempt.workflow_run_id = job_id
            board_revision = linked.task.task_revision
            if adapter_result.get("admission_only") is True:
                # The adapter has only admitted/prepared its canonical root.
                # The immutable board link is now durable, so the second
                # phase may enter the capability's existing execution path.
                if _text(task.capability_id) in {
                    "calendar.meeting-prep.v1",
                    "engineering.repo-repair.v1",
                    "work.mail-reply-draft.v1",
                }:
                    # User-owned direct adapters must explicitly cross the
                    # durable queue and claim boundaries before any
                    # provider/model contact.  The Mail reply root is
                    # admitted in the same accepted state as Calendar.
                    queued = await self.jobs.queue_job(
                        job_id,
                        expected_revision=int(projection.get("revision") or 0),
                        reason=(
                            "calendar_board_linked"
                            if _text(task.capability_id) == "calendar.meeting-prep.v1"
                            else "repo_repair_board_linked"
                            if _text(task.capability_id) == "engineering.repo-repair.v1"
                            else "mail_reply_board_linked"
                        ),
                    )
                    if _text(task.capability_id) == "engineering.repo-repair.v1":
                        from src.runtime_plugins.repository_seam import repository_unavailable
                        if repository_unavailable():
                            # #1328: the seam's admission decision, the last step
                            # before the claim. The linked root stays queued with
                            # nothing claimed, reserved or contacted; recovery
                            # claims it once the seam is active.
                            result["deferred"] = True
                            return result
                    projection = await self.jobs.claim_job(
                        job_id,
                        owner=(
                            attempt.lease_owner or self.runner_id
                            if _text(task.capability_id) == "engineering.repo-repair.v1"
                            else self.runner_id
                        ),
                        lease_seconds=max(
                            1,
                            min(
                                int(runtime_seconds),
                                180
                                if _text(task.capability_id) == "calendar.meeting-prep.v1"
                                else MAX_RUNTIME_SECONDS,
                            ),
                        ),
                        expected_state="queued",
                        expected_revision=int(queued.get("revision") or 0),
                        expected_fencing_token=int(queued.get("fencing_token") or 0),
                    )
                executed = await self._execute_direct_adapter(
                    task,
                    attempt,
                    inputs,
                    runtime_seconds=runtime_seconds,
                    admission_only=False,
                )
                returned_job_id = self._adapter_job_id(executed)
                if returned_job_id and returned_job_id != job_id:
                    raise DurableJobIdempotencyConflict(
                        "direct adapter execution returned a different durable root"
                    )
                adapter_result = executed
                projection = await self.jobs.get_job(job_id)
                if not isinstance(projection, Mapping):
                    raise DurableJobError("durable_run_projection_missing_after_execution")
            safe_status = _status(adapter_result.get("status")) or _status(projection)
            raw_reason = _text(adapter_result.get("reason_code")) or _text(projection.get("failure_reason"))
            from src.runtime_plugins.board_worker_turns import BOARD_WORKER_REFUSALS
            from src.work_board.authored_packages import is_authored
            authored_wait = is_authored(task.capability_id) and raw_reason in {
                "authored_package_capacity_held", "authored_package_higher_priority_ready"}
            reason = (raw_reason if task.capability_id == "work.document-compare.v1"
                and raw_reason in {"document_parser_capacity_held", "document_higher_priority_ready"}
                else raw_reason if authored_wait else _stable_reason_code(raw_reason))
            if authored_wait and safe_status == "queued":
                result["deferred"] = True
                return result
            if (task.capability_id == "work.document-compare.v1" and safe_status == "queued"
                and reason in {"document_parser_capacity_held", "document_higher_priority_ready"}):
                # This original bounded attempt owns queued work, not a
                # failed parser. The next scheduler pass retries admission
                # against the same job and deadline after actual quiescence.
                result["deferred"] = True
                return result
            unresolved = safe_status in {"unknown_external_effect", "cost_liability"} or _status(projection) in {
                "unknown_external_effect",
                "cost_liability",
            }
            if unresolved:
                await self._project(
                    task,
                    attempt,
                    board_revision=board_revision,
                    status=WorkBoardStatus.blocked,
                    outcome="unknown_effect",
                    block_kind="unknown_effect",
                    block_reason="reconcile_admission_binding",
                    result_refs=[{"job_id": job_id, "workflow_run_id": job_id, "status": "unknown", "recovery_action": "reconcile_admission_binding"}],
                )
                result["blocked"] = True
                return result
            # A routine can wait for explicit operator approval or publication
            # review. Reflect that wait on the same card and release its board
            # lease; the immutable attempt/run link remains available for a
            # same-card recovery after the exact approval is resolved.
            if _text(task.capability_id) == "guardian-routine.v1" and safe_status in {
                "awaiting_approval",
                "awaiting_publication_preview",
                "awaiting_publication_approval",
            }:
                await self._pause_routine_for_operator(
                    task,
                    attempt,
                    projection,
                    reason=safe_status,
                )
                result[safe_status] = True
                return result
            if _text(task.capability_id) == "engineering.repo-repair.v1" and safe_status == "paused":
                await self._pause_repo_repair_for_operator(
                    task,
                    attempt,
                    projection,
                    reason=_text(adapter_result.get("reason_code")) or "repo_repair_code_egress_review",
                )
                result["paused"] = True
                return result
            if _text(task.capability_id) == "engineering.repo-repair.v1" and safe_status == "awaiting_approval":
                await self._pause_repo_repair_for_operator(
                    task,
                    attempt,
                    projection,
                    reason="review_repo_repair_proposal",
                )
                result["awaiting_approval"] = True
                return result
            # GitHub prepare creates the exact durable approval job but must
            # not publish while the operator is still deciding. Keep the
            # linked board attempt fenced and visible; the reconciliation
            # pass consumes only that same approved job later.
            if _text(task.capability_id) == "work.github-followthrough.v1" and safe_status == "awaiting_approval":
                result["awaiting_approval"] = True
                return result
            direct_proof = self._direct_readback(adapter_result, projection, job_id)
            if is_tool_package(task.capability_id) or task.capability_id == "work.document-compare.v1":
                async with self.session_provider() as cancel_db:
                    cancelled = await cancel_db.scalar(select(WorkBoardAttempt.cancel_requested_at).where(
                        WorkBoardAttempt.attempt_id==attempt.attempt_id,WorkBoardAttempt.workflow_run_id==job_id,
                        WorkBoardAttempt.fencing_token==attempt.fencing_token))
                if cancelled is not None:
                    # The explicit cancellation owner awaits this actual
                    # worker and owns its terminal Board projection. Do not
                    # race that writer with a second blocked projection.
                    result["blocked"] = True
                    return result
            if direct_proof is not None:
                if task.capability_id == "inference.near-text.v1":
                    from src.work_board.near_text_native import read_output
                    async with self.session_provider() as near_db:
                        near_run = await near_db.scalar(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id))
                        read_output(task,attempt,near_run)
                if task.capability_id == "work.document-compare.v1":
                    from src.work_board.document_compare_native import read_output, stage_current
                    await stage_current(self.jobs,task,attempt,inputs)
                    receipt,_output=read_output(task,attempt,projection)
                    if receipt["cipher_sha256"]!=direct_proof["content_sha256"]:
                        raise BoardError("document_output_readback_required","The physical output differs from the native proof")
                if task.capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
                    matching = await self._verify_cpu_completion(task, attempt, inputs, projection, direct_proof)
                    adapter_result = {**dict(adapter_result), "artifact_refs": matching}
                proof = direct_proof
                target_status = WorkBoardStatus.review if task.requires_review else WorkBoardStatus.done
                await self._project(
                    task,
                    attempt,
                    board_revision=board_revision,
                    status=target_status,
                    outcome="verified",
                    proof=proof,
                    result_refs=[{"job_id": job_id, "workflow_run_id": job_id, "status": "succeeded", "verified": True}],
                    artifact_refs=adapter_result.get("artifact_refs"),
                )
                result["completed"] = True
                return result
            block_kind = "needs_input" if safe_status in {"awaiting_approval", "needs_input"} else (
                "capability" if safe_status in {"blocked", "deferred"} or reason in BOARD_WORKER_REFUSALS else "transient"
            )
            recovery = "approve_existing_run" if block_kind == "needs_input" else (
                "retry_after_prerequisite" if block_kind == "capability" else "operator_retry"
            )
            blocked_ref = {"job_id": job_id, "workflow_run_id": job_id, "status": "blocked", "reason_code": reason or _stable_reason_code(safe_status), "recovery_action": recovery}
            if reason in BOARD_WORKER_REFUSALS:
                # The underlying owner, host or fence code: the card derives the exact fix from it (#1144).
                blocked_ref["error_code"] = _text(adapter_result.get("detail"))[:128]
            await self._project(
                task,
                attempt,
                board_revision=board_revision,
                status=WorkBoardStatus.blocked,
                outcome=reason or _stable_reason_code(safe_status),
                block_kind=block_kind,
                block_reason=reason or _stable_reason_code(safe_status),
                result_refs=[blocked_ref],
            )
            result["blocked"] = True
        except Exception as exc:
            logger.info("work board direct adapter %s reconciliation blocked: %s", task.task_id, type(exc).__name__)
            if task.capability_id == "work.document-compare.v1":
                async with self.session_provider() as cancelled_db:
                    cancelled = await cancelled_db.scalar(select(WorkBoardAttempt.cancel_requested_at).where(
                        WorkBoardAttempt.attempt_id == attempt.attempt_id,
                        WorkBoardAttempt.workflow_run_id == job_id,
                        WorkBoardAttempt.fencing_token == attempt.fencing_token))
                if cancelled is not None:
                    result["blocked"] = True
                    return result
            if linked_ok:
                # Mail source/authority drift is a deterministic, pre-draft
                # terminal outcome.  The direct adapter still owns its lease
                # when it raises, so settle that exact durable root before
                # generic reconciliation observes a live lease and leaves
                # the board running forever.  Ambiguous failures deliberately
                # stay on the existing reconciliation path.
                near_known_cost = _near_known_cost_failure(exc) if _text(task.capability_id) in {
                    "work.mail-reply-draft.v1", "calendar.meeting-prep.v1"} else None
                if near_known_cost is not None or (
                    _text(task.capability_id) == "work.mail-reply-draft.v1"
                    and _safe_error_code(exc)
                    in {"mail_reply_source_drift", "mail_reply_authority_stale"}
                ):
                    # #1159: a NEAR TEE known-cost failure (truncated or
                    # mismatched answer) was settled from NEAR billing and
                    # adopted nothing; close the root blocked with its code.
                    try:
                        current_projection = await self.jobs.get_job(job_id)
                        lease = (
                            _mapping_field(current_projection, "lease")
                        )
                        if (
                            isinstance(current_projection, Mapping)
                            and _status(current_projection) == "running"
                            and _text(lease.get("owner"))
                            and int(lease.get("fencing_token") or 0) > 0
                        ):
                            await self.jobs.transition_job(
                                job_id,
                                "blocked",
                                owner=_text(lease.get("owner")),
                                fencing_token=int(lease.get("fencing_token") or 0),
                                expected_state="running",
                                expected_revision=int(current_projection.get("revision") or 0),
                                reason=near_known_cost or _safe_error_code(exc),
                                result={"memory_status": "no_learning"},
                                result_summary=(_NOT_ADOPTED_SUMMARY
                                    if near_known_cost else "Mail reply authority changed before draft publication"),
                            )
                    except Exception:
                        # A concurrent recovery/lease transition owns the
                        # durable outcome; retain the conservative reconcile
                        # path rather than guessing which writer won.
                        logger.info("mail reply terminal drift settlement raced for %s", job_id)
                reconciled = None
                if near_known_cost is not None:
                    try:
                        current_job = await self.jobs.get_job(job_id)
                        if not isinstance(current_job, Mapping) or _status(current_job) != "blocked":
                            raise RuntimeError("near known-cost root not closed")
                        current = await self._refresh_claim(claim)
                        await self._project(
                            current.task,
                            current.attempt,
                            board_revision=current.task.task_revision,
                            status=WorkBoardStatus.blocked,
                            outcome=near_known_cost,
                            block_kind="capability",
                            block_reason=near_known_cost,
                            result_refs=[{"job_id": job_id, "workflow_run_id": job_id, "status": "blocked",
                                "reason_code": near_known_cost, "recovery_action": "retry_after_prerequisite"}],
                            lease_owner=current.attempt.lease_owner or self.runner_id,
                        )
                        reconciled = True
                    except Exception:
                        reconciled = None  # The conservative reconcile path below owns it.
                if reconciled:
                    pass
                elif _safe_error_code(exc) == "calendar_reconciliation_required":
                    try:
                        current = await self._refresh_claim(claim)
                        await self._project(
                            current.task,
                            current.attempt,
                            board_revision=current.task.task_revision,
                            status=WorkBoardStatus.blocked,
                            outcome="calendar_reconciliation_required",
                            block_kind="unknown_effect",
                            block_reason="calendar_reconciliation_required",
                            result_refs=[
                                {
                                    "job_id": job_id,
                                    "workflow_run_id": job_id,
                                    "status": "unknown",
                                    "reason_code": "calendar_reconciliation_required",
                                    "recovery_action": "reconcile_external_effect",
                                }
                            ],
                            lease_owner=current.attempt.lease_owner or self.runner_id,
                        )
                        reconciled = True
                    except Exception:
                        reconciled = False
                else:
                    reconciled = await self._reconcile_linked_failure(claim, job_id)
                if not reconciled:
                    await self._project_blocked(claim, "unknown_effect", "reconcile_admission_binding")
            else:
                await self._project_blocked(claim, "unknown_effect", "reconcile_admission_binding")
            result["blocked"] = True
        return result

    async def _current_github_consent(self, task: WorkBoardTask, projection=None) -> bool:
        """Derive exact connection consent; this Boolean is only readiness."""
        try:
            from src.extensions.github_consent import require_followthrough_consent
            authority = (projection or {}).get("declared_authority") or {}
            inputs = _resolve_parse_typed_input(task)
            await require_followthrough_consent(principal=task.owner_principal_id,
                root=task.owner_session_id, action=authority.get("action") or inputs.get("action"),
                repository=authority.get("repository"),
                revision=authority.get("connection_revision") or inputs.get("connection_revision"),
                binding=authority.get("github_consent") if projection else None)
            return True
        except Exception:
            return False

    async def _resume_github_followthrough(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        job_id: str,
        projection: Mapping[str, Any],
    ) -> tuple[Mapping[str, Any], dict[str, Any]]:
        """Consume one exact approved GitHub job without creating a new root.

        Prepare owns admission and the approval row.  This recovery seam only
        reads that binding, waits while approval is pending, and calls the
        existing GitHub execution service after the current owner grant is
        re-authenticated.  It never derives a second operation identity.
        """

        authority = (
            _as_mapping(projection.get("declared_authority"))
        )
        owner = _as_mapping(projection.get("owner"))
        idempotency = _as_mapping(projection.get("idempotency"))
        if (
            _text(projection.get("job_id") or projection.get("run_identity")) != _text(job_id)
            or _text(attempt.workflow_run_id) != _text(job_id)
            or _text(owner.get("kind")) != "user"
            or _text(owner.get("principal_id")) != _text(task.owner_principal_id)
            or _text(projection.get("session_id")) != _text(task.owner_session_id)
            or _text(projection.get("operator_session_id")) != _text(task.owner_session_id)
            or _text(projection.get("job_kind")) != "github_followthrough_v1"
            or _text(projection.get("capability_version")) != "1"
            or _text(projection.get("goal_id")) != _text(task.goal_id)
            or int(projection.get("goal_revision") or 0) != int(task.goal_revision)
            or _text(authority.get("capability_id")) != "work.github-followthrough.v1"
            or _text(idempotency.get("scope")) != "work-board-attempt"
            or _text(idempotency.get("key")) != f"{task.task_id}:{attempt.attempt_id}"
        ):
            return projection, {
                "status": "blocked",
                "reason_code": "approval_job_binding_mismatch",
                "recovery_action": "reconcile_admission_binding",
            }
        approval_id = _text(authority.get("approval_id"))
        if not approval_id:
            return projection, {
                "status": "blocked",
                "reason_code": "approval_not_current",
                "recovery_action": "reconcile_admission_binding",
            }
        approval = await _resolve_approval_repository().get(approval_id)
        if approval is None:
            return projection, {
                "status": "blocked",
                "reason_code": "approval_not_current",
                "recovery_action": "reconcile_admission_binding",
            }
        approval_details = _load_json_mapping(getattr(approval, "details_json", None))
        if (
            _text(getattr(approval, "owner_principal_id", None)) != _text(task.owner_principal_id)
            or _text(getattr(approval, "operator_session_id", None)) != _text(task.owner_session_id)
            or _text(approval_details.get("durable_job_id")) != _text(job_id)
        ):
            return projection, {
                "status": "blocked",
                "reason_code": "approval_job_binding_mismatch",
                "recovery_action": "reconcile_admission_binding",
            }
        approval_status = _text(getattr(approval, "status", None))
        if approval_status in {"pending", "requested"}:
            return projection, {
                "status": "awaiting_approval",
                "approval_id": approval_id,
            }
        if approval_status == "consumed":
            from src.extensions.github_followthrough import _consumed_approval_resume_is_current

            if not _consumed_approval_resume_is_current(projection, approval):
                return projection, {
                    "status": "blocked",
                    "reason_code": "approval_not_current",
                    "recovery_action": "reconcile_admission_binding",
                }
        elif approval_status != "approved":
            if approval_status in {"denied", "expired"}:
                # A terminal approval can be safely retried only before the
                # publication effect has been created.  Cancellation is done
                # through the existing owner/session-bound service, then the
                # durable job is reread so a racing dispatch or malformed
                # ledger stays in reconciliation instead of becoming Retry.
                effects = projection.get("effects")
                if not isinstance(effects, list) or effects:
                    return projection, {
                        "status": "blocked",
                        "reason_code": "unknown_effect",
                        "unknown_effect": True,
                        "recovery_action": "reconcile_external_effect",
                    }
                from src.extensions.github_followthrough import GitHubFollowthroughService

                try:
                    await GitHubFollowthroughService().cancel(
                        owner_principal_id=task.owner_principal_id,
                        owner_session_id=task.owner_session_id,
                        job_id=job_id,
                    )
                except Exception:
                    # A terminal transition race is resolved from canonical
                    # durable state below.  No exception summary is exposed.
                    pass
                latest = await self.jobs.get_job(job_id)
                latest_effects = (
                    latest.get("effects")
                    if isinstance(latest, Mapping) and isinstance(latest.get("effects"), list)
                    else None
                )
                if _status(latest) != "cancelled" or latest_effects is None or latest_effects:
                    return latest if isinstance(latest, Mapping) else projection, {
                        "status": "blocked",
                        "reason_code": "unknown_effect",
                        "unknown_effect": True,
                        "recovery_action": "reconcile_external_effect",
                    }
                return latest, {
                    "status": "blocked",
                    "reason_code": f"approval_{approval_status}",
                    "recovery_action": "retry_after_prerequisite",
                    "retry_safe_after_terminal_cancel": True,
                }
            return projection, {
                "status": "blocked",
                "reason_code": "approval_not_current",
                "recovery_action": "retry_after_prerequisite",
            }
        if not await self._current_github_consent(task, projection):
            return projection, {
                "status": "blocked",
                "reason_code": "external_mutation_grant_required",
                "recovery_action": "retry_after_prerequisite",
            }

        from src.extensions.github_followthrough import GitHubFollowthroughService

        try:
            await GitHubFollowthroughService().execute(
                owner_principal_id=task.owner_principal_id,
                owner_session_id=task.owner_session_id,
                job_id=job_id,
                external_mutation_granted=True,
            )
        except Exception as exc:
            latest = await self.jobs.get_job(job_id) or projection
            latest_effects = _as_list(latest.get("effects")) if isinstance(latest, Mapping) else []
            unknown = _status(latest) in UNCERTAIN_EXTERNAL_EFFECT_STATUSES or any(
                isinstance(effect, Mapping)
                and _status(effect.get("status")) in {"unknown", "intent", "dispatched"}
                for effect in latest_effects
            )
            return latest, {
                "status": "blocked",
                "reason_code": "unknown_effect" if unknown else _safe_error_code(exc),
                "unknown_effect": unknown,
                "recovery_action": "reconcile_external_effect" if unknown else "retry_after_prerequisite",
            }
        latest = await self.jobs.get_job(job_id) or projection
        latest_effects = _as_list(latest.get("effects")) if isinstance(latest, Mapping) else []
        latest_uncertain = _status(latest) in UNCERTAIN_EXTERNAL_EFFECT_STATUSES or any(
            isinstance(effect, Mapping)
            and _status(effect.get("status")) in {"unknown", "intent", "dispatched"}
            for effect in latest_effects
        )
        if latest_uncertain:
            return latest, {
                "status": "blocked",
                "approval_id": approval_id,
                "reason_code": "unknown_effect",
                "unknown_effect": True,
                "recovery_action": "reconcile_external_effect",
            }
        return latest, {
            "status": _status(latest) or "blocked",
            "approval_id": approval_id,
        }

    async def _verify_cpu_completion(self, task, attempt, inputs, projection, proof):
        from src.work_board.pipeline_cpu import read_output
        from src.work_board.pipelines import validate_cpu_current
        await validate_cpu_current(task, attempt, inputs, session_provider=self.session_provider)
        self._canonical_identity_from_projection(task, attempt, inputs, projection)
        matching = [item for item in projection.get("artifacts", []) if isinstance(item, Mapping)
            and item.get("content_sha256") == proof["content_sha256"] and item.get("exists")]
        if len(matching) != 1 or not any(isinstance(effect, Mapping)
            and effect.get("receipt_kind") == "readback" and effect.get("status") == "succeeded"
            and effect.get("target_path") == matching[0].get("file_path")
            and effect.get("content_sha256") == proof["content_sha256"] for effect in projection.get("effects", [])):
            raise BoardError("pipeline_output_unverified", "The CPU output needs exact independent readback")
        read_output(matching[0]["file_path"], proof["content_sha256"])
        await self._consume_v2_leaf_artifact(task)
        return matching


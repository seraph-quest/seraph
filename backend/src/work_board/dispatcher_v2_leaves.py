"""Procedure v2 leaf validation, admission, execution, and linked pipeline helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import Any, Mapping, cast
import uuid

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import aliased
from sqlmodel import col, select

from config.settings import settings
from src.auth.service import AuthFailure
from src.db.engine import get_session
from src.goals.repository import deserialize_admission_budget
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
from src.utils.clock import get_clock
from src.work_board.contracts import PROCEDURE_LEAF_SCOPE
from src.work_board.dispatcher_contracts import (
    DEFAULT_RUNTIME_SECONDS,
    DISPATCHER_PRINCIPAL,
    DISPATCHER_SERVICE,
    DISPATCHER_SESSION,
    MAX_RUNTIME_SECONDS,
    ProcedureChildBinding,
    TypedInputError,
    _NOT_ADOPTED_SUMMARY,
    _WorkBoardDispatcherBase,
    _as_list,
    _as_mapping,
    _board_attempt_uuid,
    _lease,
    _load_json_mapping,
    _mapping_field,
    _near_known_cost_failure,
    _now,
    _resolve_authenticate_session,
    _resolve_parse_typed_input,
    _safe_digest,
    _safe_error_code,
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
)

logger = logging.getLogger("src.work_board.dispatcher")


class DispatcherV2LeafMixin(_WorkBoardDispatcherBase):
    """Linked pipeline recovery and native procedure v2 leaf lifecycle."""

    async def _related_source_references(self, task, inputs, before_boundary, bindings):
        from src.extensions.source_operations import collect_connected_task_references
        return await collect_connected_task_references(self.connection_sync_runtime,
            WorkBoardOwner(principal_id=task.owner_principal_id, session_id=task.owner_session_id),
            goal_id=task.goal_id, goal_revision=int(task.goal_revision),
            selections=inputs.get("connected_sources"), before_boundary=before_boundary, bindings=bindings)

    async def _advance_linked_pipeline(self, task):
        from src.work_board import pipelines
        from src.db.models import GuardianOpportunity, WorkBoardProposal
        if not task.pipeline_operation_id or task.capability_id not in {"browser.public-task.v1", "work.evidence-dossier.v1"}:
            return
        owner = WorkBoardOwner(principal_id=task.owner_principal_id, session_id=task.owner_session_id)
        operation_id = task.pipeline_operation_id
        try:
            async with self.session_provider() as db:
                row = await db.get(WorkBoardProposal, operation_id)
                if row is None or row.kind != pipelines.PIPELINE_KIND or row.status != "accepted" or not row.opportunity_id:
                    return
                opportunity = await db.get(GuardianOpportunity, row.opportunity_id)
                if opportunity is None or opportunity.status != "planned" or opportunity.proposal_id != row.proposal_id:
                    return
                value = pipelines.unpack(row)
                retained = value.get("advance_request") or {}
                expected = retained.get("expected_revision") if retained.get("state") == "reserved" else row.revision
                await pipelines.advance(db, owner, operation_id, expected)
        except Exception as exc:
            # Producer Done is durable; a bounded handoff failure cannot undo it.
            try:
                async with self.session_provider() as db:
                    await pipelines.record_recovery(db, owner, operation_id, getattr(exc, "code", None))
            except Exception:
                logger.warning("linked pipeline recovery receipt unavailable")

    async def _recover_linked_pipelines(self):
        from src.db.models import GuardianOpportunity, WorkBoardProposal, WorkBoardLink
        from src.work_board.pipeline_contracts import PIPELINE_KIND, CAPABILITIES, SLOTS
        parent, child = aliased(WorkBoardTask), aliased(WorkBoardTask)
        base = select(WorkBoardProposal.created_at, WorkBoardProposal.proposal_id,
                      func.min(parent.task_id)).join(GuardianOpportunity,
            GuardianOpportunity.proposal_id == WorkBoardProposal.proposal_id).join(child,
            child.pipeline_operation_id == WorkBoardProposal.proposal_id).join(WorkBoardLink,
            WorkBoardLink.child_task_id == child.task_id).join(parent,
            parent.task_id == WorkBoardLink.parent_task_id).where(
            WorkBoardProposal.kind == PIPELINE_KIND, WorkBoardProposal.status == "accepted",
            WorkBoardProposal.opportunity_id == GuardianOpportunity.id, GuardianOpportunity.status == "planned",
            child.pipeline_slot.in_(SLOTS[1:]), child.capability_id.in_(CAPABILITIES[1:]),
            child.status == WorkBoardStatus.triage, child.input_artifact_id.is_(None),
            parent.pipeline_operation_id == WorkBoardProposal.proposal_id, parent.status == WorkBoardStatus.done
            ).group_by(WorkBoardProposal.created_at, WorkBoardProposal.proposal_id)
        # At most two indexed keyset pages, twenty returned candidates total.
        after = self._pipeline_recovery_after
        statement = base
        if after is not None:
            statement = statement.where(or_(WorkBoardProposal.created_at > after[0],
                and_(WorkBoardProposal.created_at == after[0], WorkBoardProposal.proposal_id > after[1])))
        async with self.session_provider() as db:
            candidates = (await db.execute(statement.order_by(WorkBoardProposal.created_at, WorkBoardProposal.proposal_id).limit(20))).all()
            if not candidates and after is not None:
                self._pipeline_recovery_after = None
                candidates = (await db.execute(base.order_by(WorkBoardProposal.created_at, WorkBoardProposal.proposal_id).limit(20))).all()
        for created_at, operation_id, task_id in candidates:
            self._pipeline_recovery_after = (created_at, operation_id)
            async with self.session_provider() as db:
                task = await db.scalar(select(WorkBoardTask).where(WorkBoardTask.task_id == task_id).execution_options(populate_existing=True))
            if task is not None:
                await self._advance_linked_pipeline(task)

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
        """Execute one v2 leaf through its existing capability owner."""

        step_id = _text(step.get("step_id"))
        values: Mapping[str, Any] = {}
        executable = descriptor.get("executable_steps")
        if isinstance(executable, Mapping):
            candidate = executable.get(step_id)
            if isinstance(candidate, Mapping):
                values = candidate
        elif executable is not None:
            return {
                "status": "blocked",
                "reason_code": "procedure_descriptor_steps_invalid",
                "recovery_action": "reconcile_admission_binding",
                "memory_status": "no_learning",
            }
        if _text(step.get("capability_id")) == "guardian.research-watch.v1":
            from src.guardian.source_watch import source_watch_service

            watch_id = _text(values.get("watch_id"))
            expected_value = values.get("expected_plan_revision")
            if not watch_id or type(expected_value) is not int or expected_value < 1:
                return {"status": "blocked", "reason_code": "watch_input_binding_invalid", "memory_status": "no_learning"}
            expected_revision = expected_value
            binding = _as_mapping(child.get("_v2_watch_binding"))
            child_authority = _as_mapping(child.get("declared_authority"))
            routine_parent_id = _text(binding.get("parent_job_id") or child_authority.get("routine_parent_job_id")) or None
            routine_parent_fence = binding.get("parent_fencing_token")
            if routine_parent_fence is None:
                routine_parent_fence = child_authority.get("routine_parent_fencing_token")
            routine_step_id = _text(binding.get("step_id") or child_authority.get("routine_step_id")) or None
            routine_parent_deadline_at = None
            if routine_parent_id:
                parent_projection = await self.jobs.get_job(routine_parent_id)
                if not isinstance(parent_projection, Mapping):
                    return {
                        "status": "blocked",
                        "reason_code": "procedure_parent_missing",
                        "memory_status": "no_learning",
                    }
                routine_parent_deadline_at = parent_projection.get("deadline_at")

            async def routine_parent_guard() -> bool:
                """Re-read the canonical parent Board fence before Watch I/O."""

                authority = _as_mapping(child.get("declared_authority"))
                parent_job_id = _text(binding.get("parent_job_id") or authority.get("routine_parent_job_id"))
                parent_fence = binding.get("parent_fencing_token")
                if parent_fence is None:
                    parent_fence = authority.get("routine_parent_fencing_token")
                try:
                    result = await self._browser_assert_current(
                        task_id=task.task_id,
                        attempt_id=attempt.attempt_id,
                        owner_principal_id=task.owner_principal_id,
                        owner_session_id=task.owner_session_id,
                        board_task_revision=int(task.task_revision),
                        board_fencing_token=int(attempt.fencing_token),
                        input_artifact_id=task.input_artifact_id,
                        durable_job_id=_text(child.get("job_id") or child.get("run_identity")),
                        routine_parent_job_id=parent_job_id,
                        routine_parent_fencing_token=int(parent_fence or 0),
                        routine_step_id=step_id,
                    )
                except Exception:
                    return False
                return result is True

            result = await source_watch_service.run_watch(
                watch_id,
                occurrence_id=_text(binding.get("occurrence_id"))
                or _text((child.get("declared_authority") or {}).get("occurrence_id"))
                or _text((child.get("inputs") or {}).get("occurrence_id"))
                or _text(child.get("child_occurrence_id")),
                expected_plan_revision=expected_revision,
                expected_owner_session_id=task.owner_session_id,
                routine_parent_job_id=routine_parent_id,
                routine_parent_fencing_token=int(routine_parent_fence or 0) if routine_parent_id else None,
                routine_step_id=routine_step_id,
                routine_parent_deadline_at=routine_parent_deadline_at,
                routine_parent_guard=routine_parent_guard,
            )
            return dict(result)
        if _text(step.get("capability_id")) in {"browser.public-task.v1", "calendar.meeting-prep.v1"}:
            procedure_binding = child.get("_procedure_binding")
            if not isinstance(procedure_binding, ProcedureChildBinding):
                return {
                    "status": "blocked",
                    "reason_code": "procedure_leaf_board_binding_unavailable",
                    "recovery_action": "reconcile_admission_binding",
                    "memory_status": "no_learning",
                }
            child_task = procedure_binding.child_task
            child_attempt = procedure_binding.child_attempt
            capability_id = _text(step.get("capability_id"))
            if capability_id == "browser.public-task.v1":
                return await self._execute_v2_browser_leaf(
                    child_task,
                    child_attempt,
                    child,
                    runtime_seconds=runtime_seconds,
                )
            return await self._execute_v2_calendar_leaf(
                child_task,
                child_attempt,
                child,
                runtime_seconds=runtime_seconds,
            )
        return {
            "status": "blocked",
            "reason_code": "procedure_leaf_board_binding_unavailable",
            "recovery_action": "reconcile_admission_binding",
            "memory_status": "no_learning",
        }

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
        """Build the only server-side Calendar/Browser child-root selector."""

        try:
            binding = ProcedureChildBinding.build(
                parent=parent,
                step=step,
                descriptor=descriptor,
                child_id=child_id,
                child_task=child_task,
                child_attempt=child_attempt,
                input_payload=input_payload,
                child_admission_task_revision=child_admission_task_revision,
            )
        except (TypeError, ValueError, KeyError) as exc:
            raise DurableJobError("procedure_child_binding_invalid") from exc
        if (
            binding.child_capability_id not in {"browser.public-task.v1", "calendar.meeting-prep.v1"}
            or binding.child_capability_version != "1"
            or not binding.parent_job_id
            or binding.parent_fencing_token <= 0
            or not binding.parent_plan_digest
            or binding.parent_goal_revision < 1
            or binding.parent_board_fencing_token <= 0
            or not binding.child_job_id
            or not binding.child_input_artifact_id
            or not binding.child_input_artifact_digest
            or binding.child_goal_revision < 1
            or binding.child_admission_task_revision < 1
        ):
            raise DurableJobError("procedure_child_binding_invalid")
        expected_step = {
            "browser.public-task.v1": "public_browser_check",
            "calendar.meeting-prep.v1": "selected_meeting_prep",
        }[binding.child_capability_id]
        if binding.step_id != expected_step:
            raise DurableJobError("procedure_child_step_invalid")
        return binding

    async def _validate_v2_parent_board_binding(
        self,
        *,
        parent: Mapping[str, Any],
        parent_id: str,
        parent_fencing_token: int,
    ) -> None:
        """Re-read the routine's canonical Board task/attempt before replay.

        The durable routine projection is only a recovery hint.  A cancelled
        or re-fenced parent Board attempt must stop adoption before a terminal
        child result is projected onto the next procedure step.
        """

        authority = _as_mapping(parent.get("declared_authority"))
        task_id = _text(authority.get("board_task_id"))
        attempt_id = _text(authority.get("board_attempt_id"))
        owner_id = _text(authority.get("principal"))
        session_id = _text(authority.get("session_id"))
        expected_revision = int(authority.get("board_task_revision") or 0)
        expected_board_fence = int(authority.get("board_fencing_token") or 0)
        goal_id = _text(parent.get("goal_id") or authority.get("goal_id"))
        goal_revision = int(parent.get("goal_revision") or authority.get("goal_revision") or 0)
        if (
            not task_id
            or not attempt_id
            or not owner_id
            or not session_id
            or expected_revision < 1
            or expected_board_fence < 1
            or goal_revision < 1
            or expected_board_fence <= 0
        ):
            raise DurableJobError("procedure_parent_board_binding_missing")
        if _text(parent.get("job_id") or parent.get("run_identity")) != parent_id:
            raise DurableJobError("procedure_parent_identity_stale")
        parent_lease = _as_mapping(parent.get("lease"))
        if (
            _text(parent.get("status")) != "running"
            or int(parent_lease.get("fencing_token") or 0) != int(parent_fencing_token)
            or int(parent_fencing_token) < 1
        ):
            raise DurableJobError("procedure_parent_authority_stale")
        owner = WorkBoardOwner(principal_id=owner_id, session_id=session_id)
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
        observed_at = _utc_datetime(self.now())
        if attempt is None or not (
            task.status is WorkBoardStatus.running
            and int(task.task_revision) >= expected_revision
            and _text(task.owner_principal_id) == owner_id
            and _text(task.owner_session_id) == session_id
            and _text(task.goal_id) == goal_id
            and int(task.goal_revision) == goal_revision
            and int(attempt.fencing_token or 0) == expected_board_fence
            and _text(attempt.lease_owner) == self.runner_id
            and attempt.lease_expires_at is not None
            and _utc_datetime(attempt.lease_expires_at) > observed_at
            and attempt.ended_at is None
            and attempt.cancel_requested_at is None
            and _text(attempt.workflow_run_id) in {"", parent_id}
        ):
            raise DurableJobError("procedure_parent_board_binding_stale")

    async def _validate_v2_replay_binding(
        self,
        *,
        parent: Mapping[str, Any],
        child: Mapping[str, Any],
        checkpoint: Mapping[str, Any],
        step: Mapping[str, Any],
        expected_child_id: str,
    ) -> Mapping[str, Any] | None:
        """Validate a terminal native child without contacting its adapter."""

        parent_id = _text(parent.get("job_id") or parent.get("run_identity"))
        parent_lease = _as_mapping(parent.get("lease"))
        parent_fence = int(parent_lease.get("fencing_token") or 0)
        # Replay adoption is a terminal write boundary.  Revalidate every
        # mutable parent authority before inspecting any native proof so a
        # stale Watch/Browser/Calendar receipt cannot be adopted after logout,
        # Goal revision, routine, lease, or Board cancellation.
        if not await self._validate_v2_parent_current(
            routine_parent_job_id=parent_id,
            routine_parent_fencing_token=parent_fence,
        ):
            raise DurableJobError("procedure_parent_authority_stale")
        await self._validate_v2_parent_board_binding(
            parent=parent,
            parent_id=parent_id,
            parent_fencing_token=parent_fence,
        )
        payload = _as_mapping(checkpoint.get("payload"))
        capability_id = _text(step.get("capability_id"))
        if capability_id == "guardian.research-watch.v1":
            return {"verified": True, "parent_board_revalidated": True}
        if capability_id not in {"browser.public-task.v1", "calendar.meeting-prep.v1"}:
            raise DurableJobError("procedure_child_capability_invalid")
        authority = _as_mapping(parent.get("declared_authority"))
        owner_id = _text(authority.get("principal"))
        session_id = _text(authority.get("session_id"))
        child_task_id = _text(payload.get("child_task_id"))
        child_attempt_id = _text(payload.get("child_attempt_id"))
        artifact_id = _text(payload.get("child_input_artifact_id"))
        if not child_task_id or not child_attempt_id or not artifact_id:
            raise DurableJobError("procedure_child_binding_missing")
        owner = WorkBoardOwner(principal_id=owner_id, session_id=session_id)
        async with self.session_provider() as db:
            child_task = await self.repository.get_task(db, owner, child_task_id)
            child_attempt = (
                await db.execute(
                    select(WorkBoardAttempt).where(
                        WorkBoardAttempt.task_id == child_task_id,
                        WorkBoardAttempt.attempt_id == child_attempt_id,
                    )
                )
            ).scalar_one_or_none()
            artifact = await db.get(WorkBoardInputArtifact, artifact_id)
        if child_attempt is None or artifact is None:
            raise DurableJobError("procedure_child_binding_missing")
        if child_attempt.ended_at is None or _text(child_attempt.outcome) != "verified":
            raise DurableJobError("procedure_child_terminal_unverified")
        descriptor = _as_mapping(parent.get("inputs"))
        binding = self._build_procedure_child_binding(
            parent=parent,
            step=step,
            descriptor=descriptor,
            child_id=expected_child_id,
            child_task=child_task,
            child_attempt=child_attempt,
            input_payload=(
                descriptor.get("executable_steps", {}).get(_text(step.get("step_id")), {})
                if isinstance(descriptor.get("executable_steps"), Mapping)
                else {}
            ),
            child_admission_task_revision=(
                int(raw_child_rev)
                if type(raw_child_rev := payload.get("child_admission_task_revision")) is int
                else None
            ),
        )
        await self._validate_procedure_child_binding(binding, projection=child)
        return {"verified": True, "parent_board_revalidated": True, "child_board_revalidated": True}

    async def _validate_v2_parent_current(self, **binding: Any) -> bool:
        """Revalidate one managed procedure parent before coordinator writes.

        The durable parent projection is only a recovery index.  Before a
        procedure can publish a leaf result, re-read every mutable authority
        that can revoke that result: the durable lease/deadline, the Board
        task and attempt, the authenticated operator session, the current
        Goal, and the reviewed routine/version selector.  This callback is a
        server-only seam; its caller cannot supply replacement authority.
        """

        parent_id = _text(binding.get("routine_parent_job_id"))
        if not parent_id:
            return False
        try:
            parent_fence = int(binding.get("routine_parent_fencing_token") or 0)
        except (TypeError, ValueError, OverflowError):
            return False
        parent = await self.jobs.get_job(parent_id)
        if not isinstance(parent, Mapping) or parent_fence < 1:
            return False
        if (
            _text(parent.get("job_id") or parent.get("run_identity")) != parent_id
            or _text(parent.get("status")) != "running"
            or _text(parent.get("job_kind")) != "guardian_routine_v2"
            or _text(parent.get("capability_version")) != "guardian-routine.v2"
        ):
            return False
        parent_lease = _as_mapping(parent.get("lease"))
        lease_owner = _text(parent_lease.get("owner"))
        persisted_fence = parent_lease.get("fencing_token")
        if (
            not lease_owner
            or type(persisted_fence) is not int
            or persisted_fence != parent_fence
            or parent_fence < 1
        ):
            return False
        # Re-read the canonical durable row through its lease CAS.  This
        # catches a cancellation, fence rollover, or lease expiry between the
        # projection read and this boundary.  Use the returned projection for
        # all subsequent identity checks rather than the stale first read.
        try:
            parent = await self.jobs.assert_active_lease(
                parent_id,
                owner=lease_owner,
                fencing_token=parent_fence,
            )
        except Exception:
            return False
        if not isinstance(parent, Mapping):
            return False
        deadline_raw = parent.get("deadline_at")
        try:
            if not isinstance(deadline_raw, str) or not deadline_raw.strip():
                return False
            deadline = datetime.fromisoformat(deadline_raw.replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            if _utc_datetime(deadline) <= _utc_datetime(self.now()):
                return False
        except (TypeError, ValueError, OverflowError):
            return False

        authority = parent.get("declared_authority")
        if not isinstance(authority, Mapping):
            return False

        def _positive_int(value: Any) -> int | None:
            return value if type(value) is int and value > 0 else None

        # The durable job projection intentionally omits its private input
        # body.  The admission authority is the canonical server-created
        # copy of the identity fields needed at this boundary.
        routine_id = _text(authority.get("routine_id"))
        routine_version = _positive_int(authority.get("routine_version"))
        expected_routine_revision = _positive_int(authority.get("routine_revision"))
        template_id = _text(authority.get("template_id"))
        plan_digest = _text(authority.get("plan_digest"))
        invocation_uuid = _text(authority.get("invocation_uuid"))
        authority_routine_revision = _positive_int(authority.get("routine_revision"))
        if (
            not routine_id
            or routine_version is None
            or expected_routine_revision is None
            or not template_id
            or not plan_digest
            or not invocation_uuid
            or authority_routine_revision != expected_routine_revision
            or _text(authority.get("capability_id")) != "guardian-routine.v2"
        ):
            return False

        parent_goal_id = _text(parent.get("goal_id"))
        parent_goal_revision = _positive_int(parent.get("goal_revision"))
        authority_goal_id = _text(authority.get("goal_id"))
        authority_goal_revision = _positive_int(authority.get("goal_revision"))
        owner = _as_mapping(parent.get("owner"))
        owner_principal_id = _text(authority.get("principal"))
        owner_session_id = _text(authority.get("session_id"))
        if (
            not parent_goal_id
            or parent_goal_revision is None
            or authority_goal_id != parent_goal_id
            or authority_goal_revision != parent_goal_revision
            or _text(owner.get("kind")) != "user"
            or _text(owner.get("principal_id")) != owner_principal_id
            or _text(parent.get("operator_session_id") or parent.get("session_id")) != owner_session_id
            or _text(authority.get("operator_session_id") or authority.get("session_id")) != owner_session_id
            or not owner_principal_id
            or not owner_session_id
        ):
            return False

        package_digest = _text(authority.get("package_digest"))
        if not package_digest:
            return False
        try:
            await self._validate_v2_parent_board_binding(
                parent=parent,
                parent_id=parent_id,
                parent_fencing_token=parent_fence,
            )
        except DurableJobError:
            return False

        # The Board helper verifies the attempt fence and permits only its
        # known monotonic task revision advance.  Re-read the task in the
        # same current owner/goal binding and validate its Goal through the
        # repository's canonical owner/revision/status helper.
        task_id = _text(authority.get("board_task_id"))
        expected_input_artifact = _text(authority.get("input_artifact_id"))
        expected_input_digest = _text(authority.get("input_artifact_digest"))
        try:
            async with self.session_provider() as db:
                task = await self.repository.get_task(
                    db,
                    WorkBoardOwner(
                        principal_id=owner_principal_id,
                        session_id=owner_session_id,
                    ),
                    task_id,
                )
                live_goal = await self.repository.validate_task_goal(
                    db,
                    WorkBoardOwner(
                        principal_id=owner_principal_id,
                        session_id=owner_session_id,
                    ),
                    task,
                )
                if (
                    _text(task.capability_id) != "guardian-routine.v2"
                    or _text(task.task_id) != task_id
                    or int(task.goal_revision or 0) != parent_goal_revision
                    or _text(task.goal_id) != parent_goal_id
                    or _text(task.input_artifact_id) != expected_input_artifact
                    or _text(task.typed_input_digest) != expected_input_digest
                    or _text(live_goal.id) != parent_goal_id
                    or int(live_goal.revision or 0) != parent_goal_revision
                    or _text(live_goal.owner_principal_id) != owner_principal_id
                    or _text(live_goal.owner_session_id) != owner_session_id
                ):
                    return False

                # Re-read the owner-bound parent input bytes.  The durable
                # authority digest and artifact pointer identify the expected
                # source, while this decode proves the current immutable
                # envelope still names the same routine/version/revision and
                # invocation before terminal publication.
                from src.work_board.input_artifacts import resolve_input_artifact_for_task

                resolved_input = await resolve_input_artifact_for_task(
                    db,
                    WorkBoardOwner(
                        principal_id=owner_principal_id,
                        session_id=owner_session_id,
                    ),
                    artifact_id=expected_input_artifact,
                    goal_id=parent_goal_id,
                    goal_revision=parent_goal_revision,
                    capability_id="guardian-routine.v2",
                    expected_task_id=task.task_id,
                )
                parent_input = resolved_input.input
                raw_version = parent_input.get("version") if isinstance(parent_input, Mapping) else None
                raw_routine_rev = parent_input.get("expected_routine_revision") if isinstance(parent_input, Mapping) else None
                if (
                    not isinstance(parent_input, Mapping)
                    or _text(parent_input.get("routine_id")) != routine_id
                    or type(raw_version) is not int
                    or int(raw_version) != routine_version
                    or type(raw_routine_rev) is not int
                    or int(raw_routine_rev) != expected_routine_revision
                    or _text(parent_input.get("invocation_uuid")) != invocation_uuid
                ):
                    return False

                # Strictly authenticate the current session.  The explicit
                # test-only bypass remains the same narrow fixture seam used
                # by the existing native integration tests; production rows
                # always take authenticate_session and never follow a legacy
                # replacement alias.
                try:
                    operator = await _resolve_authenticate_session(owner_session_id, touch=False)
                except AuthFailure:
                    if not (
                        settings.deployment_environment == "test"
                        and settings.operator_auth_allow_unauthenticated_tests
                        and owner_session_id == "test-auth-bypass"
                        and owner_principal_id == "operator:test-bypass"
                    ):
                        return False
                else:
                    if (
                        _text(getattr(operator, "session_id", None)) != owner_session_id
                        or _text(getattr(getattr(operator, "principal", None), "principal_id", None))
                        != owner_principal_id
                    ):
                        return False

                routine = (
                    await db.execute(
                        select(GuardianRoutine).where(
                            GuardianRoutine.id == routine_id,
                            GuardianRoutine.owner_principal_id == owner_principal_id,
                            GuardianRoutine.owner_session_id == owner_session_id,
                            GuardianRoutine.state == "active",
                            GuardianRoutine.revision == authority_routine_revision,
                            GuardianRoutine.current_version == routine_version,
                        )
                    )
                ).scalar_one_or_none()
                version = (
                    await db.execute(
                        select(GuardianRoutineVersion).where(
                            GuardianRoutineVersion.routine_id == routine_id,
                            GuardianRoutineVersion.version == routine_version,
                            GuardianRoutineVersion.installed_package_digest == package_digest,
                        )
                    )
                ).scalar_one_or_none()
                if routine is None or version is None:
                    return False
                # The database rows pin the routine/version identity, while
                # the capability-pack lifecycle owns the mutable active,
                # paused, and revoked package pointer.  Re-read that pointer
                # through the existing owner-bound routine service before a
                # terminal proof can be adopted; a routine row that remains
                # active after package revocation is not executable proof.
                from src.workflows.routines import routine_service

                package_readback = routine_service._package_readback(
                    owner_principal_id,
                    owner_session_id,
                    routine_id,
                    routine_version,
                    package_digest,
                )
                if (
                    not isinstance(package_readback, Mapping)
                    or _text(package_readback.get("status")) != "active"
                    or _text(package_readback.get("digest")) != package_digest
                ):
                    return False

                # Manual invocations retain their explicit operator path. A
                # standing scheduled invocation must additionally satisfy the
                # existing finite reviewed budget, proactivity, period, and
                # quiet-hour gates.  No notification budget is consulted here:
                # task execution and unsolicited delivery are separate policy
                # decisions in the scheduler contract.
                if invocation_uuid.startswith("schedule:"):
                    from src.guardian.source_watch import _goal_admission
                    from src.workflows.procedure_service import ProcedureV2Service

                    try:
                        ProcedureV2Service._validate_schedule_goal_budget(
                            live_goal,
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                            expected_goal_revision=parent_goal_revision,
                            now=self.now(),
                        )
                    except Exception:
                        return False
                    admitted, _reason, _budget = _goal_admission(live_goal)
                    if not admitted:
                        return False
                elif getattr(live_goal, "admission_budget_json", None):
                    # An explicitly invoked parent does not need standing
                    # proactivity consent, but a present budget still bounds
                    # the execution. A malformed current budget is fail-closed.
                    budget = deserialize_admission_budget(live_goal)
                    if budget is None or int(getattr(budget, "max_runtime_seconds", 0) or 0) < 1:
                        return False
                    remaining = (_utc_datetime(deadline) - _utc_datetime(self.now())).total_seconds()
                    if remaining > int(budget.max_runtime_seconds):
                        return False
        except Exception:
            return False
        return True

    async def _validate_procedure_child_binding(
        self,
        binding: ProcedureChildBinding,
        *,
        projection: Mapping[str, Any] | None = None,
    ) -> None:
        """Revalidate parent, child board rows, artifact and native root identity.

        This check is intentionally repeated at each native boundary.  The
        dataclass is server-built, but its contents are still stale after a
        restart, cancellation, revision change, or concurrent board writer.
        """

        from src.workflows.procedure_v2_runtime import deterministic_child_job_id

        parent = await self.jobs.get_job(binding.parent_job_id)
        if not isinstance(parent, Mapping) or _text(parent.get("status")) != "running":
            raise DurableJobError("procedure_parent_authority_stale")
        parent_lease = _as_mapping(parent.get("lease"))
        if int(parent_lease.get("fencing_token") or 0) != binding.parent_fencing_token:
            raise DurableJobError("procedure_parent_fence_stale")
        parent_authority = _as_mapping(parent.get("declared_authority"))
        if (
            _text(parent_authority.get("plan_digest")) != binding.parent_plan_digest
            or _text(parent_authority.get("template_id")) != binding.parent_template_id
            or int(parent_authority.get("routine_version") or 0) != binding.parent_routine_version
            or _text(parent.get("goal_id")) != binding.parent_goal_id
            or int(parent.get("goal_revision") or 0) != binding.parent_goal_revision
            or _text(parent_authority.get("principal")) != binding.parent_owner_principal_id
            or _text(parent_authority.get("session_id")) != binding.parent_owner_session_id
        ):
            raise DurableJobError("procedure_parent_authority_stale")
        await self._validate_v2_parent_board_binding(
            parent=parent,
            parent_id=binding.parent_job_id,
            parent_fencing_token=binding.parent_fencing_token,
        )
        expected_child_id = deterministic_child_job_id(
            binding.parent_job_id,
            binding.parent_template_id,
            binding.parent_routine_version,
            binding.step_id,
        )
        if expected_child_id != binding.child_job_id:
            raise DurableJobError("procedure_child_identity_mismatch")

        owner = WorkBoardOwner(
            principal_id=binding.child_owner_principal_id,
            session_id=binding.child_owner_session_id,
        )
        async with self.session_provider() as db:
            current_task = await self.repository.get_task(db, owner, binding.child_task.task_id)
            current_attempt = (
                await db.execute(
                    select(WorkBoardAttempt).where(
                        WorkBoardAttempt.task_id == binding.child_task.task_id,
                        WorkBoardAttempt.attempt_id == binding.child_attempt.attempt_id,
                    )
                )
            ).scalar_one_or_none()
            artifact = await db.get(WorkBoardInputArtifact, binding.child_input_artifact_id)
        if current_attempt is None or artifact is None:
            raise DurableJobError("procedure_child_binding_missing")
        if (
            current_task.task_id != binding.child_task.task_id
            or int(current_task.task_revision) != int(binding.child_task.task_revision)
            or current_task.goal_id != binding.child_goal_id
            or int(current_task.goal_revision) != binding.child_goal_revision
            or current_task.owner_principal_id != binding.parent_owner_principal_id
            or current_task.owner_session_id != binding.parent_owner_session_id
            or current_task.owner_principal_id != binding.child_owner_principal_id
            or current_task.owner_session_id != binding.child_owner_session_id
            or current_task.capability_id != binding.child_capability_id
            or _text(current_task.input_artifact_id) != binding.child_input_artifact_id
            or _text(current_task.typed_input_digest) != binding.child_input_artifact_digest
            or current_attempt.attempt_id != binding.child_attempt.attempt_id
            or int(current_attempt.fencing_token) != int(binding.child_attempt.fencing_token)
            or current_attempt.task_id != binding.child_task.task_id
            or artifact.owner_principal_id != binding.child_owner_principal_id
            or artifact.owner_session_id != binding.child_owner_session_id
            or artifact.capability_id != binding.child_capability_id
            or artifact.payload_sha256 != binding.child_input_artifact_digest
            or artifact.bound_task_id != binding.child_task.task_id
        ):
            raise DurableJobError("procedure_child_binding_stale")
        if projection is None:
            return
        authority = _as_mapping(projection.get("declared_authority"))
        if (
            _text(projection.get("job_id") or projection.get("run_identity")) != binding.child_job_id
            or _text(projection.get("parent_job_id")) != binding.parent_job_id
            or _text(projection.get("parent_run_identity")) != binding.parent_job_id
            or _text(projection.get("root_run_identity")) != binding.parent_job_id
            or int(projection.get("parent_fencing_token") or 0) != binding.parent_fencing_token
            or _text(projection.get("goal_id")) != binding.child_goal_id
            or int(projection.get("goal_revision") or 0) != binding.child_goal_revision
            or _text(authority.get("routine_parent_job_id")) != binding.parent_job_id
            or int(authority.get("routine_parent_fencing_token") or 0) != binding.parent_fencing_token
            or _text(authority.get("routine_step_id")) != binding.step_id
            or (
                binding.child_capability_id == "browser.public-task.v1"
                and int(authority.get("board_task_revision") or 0)
                != binding.child_admission_task_revision
            )
            # Calendar's existing native root persists the full typed parent
            # context.  BrowserTaskRunner predates v2 and persists the
            # validated parent id/fence/step markers; the dispatcher still
            # rechecks the live parent plan before every browser effect, so
            # requiring an absent legacy authority field here would make a
            # valid native Browser root unrecoverable after restart.
            or (
                binding.child_capability_id == "calendar.meeting-prep.v1"
                and _text(authority.get("routine_parent_plan_digest")) != binding.parent_plan_digest
            )
        ):
            raise DurableJobError("procedure_child_root_binding_stale")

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
        """Admit BrowserTaskRunner's native root and link the real child card."""

        if not isinstance(binding, Mapping):
            raise DurableJobError("browser procedure child binding is missing")
        from src.browser.task_runner import BrowserTaskInput, BrowserTaskRunner

        child_task = binding.get("task")
        child_attempt = binding.get("attempt")
        if not isinstance(child_task, WorkBoardTask) or not isinstance(child_attempt, WorkBoardAttempt):
            raise DurableJobError("browser procedure child binding is invalid")
        child_admission_task_revision = int(child_task.task_revision)
        procedure_binding = self._build_procedure_child_binding(
            parent=parent,
            step=step,
            descriptor=descriptor,
            child_id=child_id,
            child_task=child_task,
            child_attempt=child_attempt,
            input_payload=_as_mapping(binding.get("input")),
        )
        await self._validate_procedure_child_binding(procedure_binding)
        browser_input = BrowserTaskInput.model_validate(binding.get("input") or {})
        max_attempts, max_outstanding = await self._effective_browser_limits(child_task)
        from src.workflows.procedure_v2_runtime import procedure_v2_runtime

        parent_remaining_seconds = procedure_v2_runtime._remaining_seconds(parent)
        native_runtime_seconds = max(
            1,
            min(int(await self._effective_runtime(child_task)), parent_remaining_seconds, 180),
        )
        runner = BrowserTaskRunner(
            jobs=self.jobs,
            runtime_controls=self._browser_assert_current,
            workspace_root=settings.workspace_dir,
        )
        admission = await runner.run(
            task_id=child_task.task_id,
            attempt_id=child_attempt.attempt_id,
            owner_principal_id=child_task.owner_principal_id,
            owner_session_id=child_task.owner_session_id,
            goal_id=child_task.goal_id,
            goal_revision=child_task.goal_revision,
            board_task_revision=child_task.task_revision,
            board_fencing_token=child_attempt.fencing_token,
            task_priority=int(child_task.priority),
            input_artifact_id=_text(child_task.input_artifact_id),
            input_artifact_digest=_text(child_task.typed_input_digest),
            inputs=browser_input,
            runtime_seconds=native_runtime_seconds,
            effective_max_attempts=max_attempts,
            effective_max_outstanding_jobs=max_outstanding,
            admission_only=True,
            durable_job_id=child_id,
            routine_parent_job_id=procedure_binding.parent_job_id,
            routine_parent_fencing_token=procedure_binding.parent_fencing_token,
            routine_step_id=procedure_binding.step_id,
        )
        job_id = self._adapter_job_id(admission)
        if _status(admission) != "admitted" or job_id != child_id:
            reason = _text(admission.get("reason_code")) or "browser_leaf_admission_blocked"
            from src.runtime_plugins.browser_seam import UNAVAILABLE_CODE as _BROWSER_UNAVAILABLE
            if reason == _BROWSER_UNAVAILABLE and await self.jobs.get_job(child_id) is None:
                # #1327: the browser seam refused inside the leaf's admission
                # insert, which rolled back: a proved admission denial (the
                # child is settled as never admitted), never an unknown effect.
                raise DurableJobAdmissionDenied(_BROWSER_UNAVAILABLE)
            raise DurableJobError(reason)
        projection = await self.jobs.get_job(child_id)
        if not isinstance(projection, Mapping):
            raise DurableJobError("browser_leaf_admission_projection_missing")
        await self._validate_procedure_child_binding(procedure_binding, projection=projection)
        expected = self._browser_expected_identity(
            child_task,
            child_attempt,
            browser_input,
            projection,
            native_runtime_seconds,
            max_attempts=max_attempts,
            max_outstanding_jobs=max_outstanding,
            durable_job_id=child_id,
            routine_parent_job_id=_text(parent.get("job_id") or parent.get("run_identity")),
            routine_parent_fencing_token=int((parent.get("lease") or {}).get("fencing_token") or 0),
            routine_step_id=_text(step.get("step_id")),
        )
        async with self.session_provider() as db:
            linked = await self.repository.link_attempt_workflow_run(
                db,
                child_task.task_id,
                child_attempt.attempt_id,
                workflow_run_id=child_id,
                expected_revision=child_task.task_revision,
                board_fence=child_attempt.fencing_token,
                lease_owner=child_attempt.lease_owner or self.runner_id,
                workflow_projection=projection,
                expected_identity=expected,
                actor_principal_id=self.runner_id,
                actor_session_id=self.runner_session,
            )
        child_task = linked.task
        child_attempt = linked.attempt
        procedure_binding = self._build_procedure_child_binding(
            parent=parent,
            step=step,
            descriptor=descriptor,
            child_id=child_id,
            child_task=child_task,
            child_attempt=child_attempt,
            input_payload=browser_input.model_dump(mode="json", exclude_none=True),
            child_admission_task_revision=child_admission_task_revision,
        )
        await self._validate_procedure_child_binding(procedure_binding, projection=projection)
        return {
            **dict(projection),
            "_procedure_binding": procedure_binding,
        }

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
        """Use the existing M5 Calendar adapter with a server-only child root."""

        if not isinstance(binding, Mapping):
            raise DurableJobError("calendar procedure child binding is missing")
        child_task = binding.get("task")
        child_attempt = binding.get("attempt")
        if not isinstance(child_task, WorkBoardTask) or not isinstance(child_attempt, WorkBoardAttempt):
            raise DurableJobError("calendar procedure child binding is invalid")
        canonical = dict(binding.get("input") or {})
        procedure_binding = self._build_procedure_child_binding(
            parent=parent,
            step=step,
            descriptor=descriptor,
            child_id=child_id,
            child_task=child_task,
            child_attempt=child_attempt,
            input_payload=canonical,
        )
        await self._validate_procedure_child_binding(procedure_binding)
        from src.workflows.procedure_v2_runtime import procedure_v2_runtime

        parent_remaining_seconds = procedure_v2_runtime._remaining_seconds(parent)
        native_runtime_seconds = max(
            1,
            min(int(await self._effective_runtime(child_task)), parent_remaining_seconds, 180),
        )
        response = await self._execute_direct_adapter(
            child_task,
            child_attempt,
            canonical,
            runtime_seconds=native_runtime_seconds,
            admission_only=True,
            procedure_binding=procedure_binding,
        )
        if self._adapter_job_id(response) != child_id:
            raise DurableJobIdempotencyConflict("calendar procedure admission returned a different root")
        projection = await self.jobs.get_job(child_id)
        if not isinstance(projection, Mapping):
            raise DurableJobError("calendar_leaf_admission_projection_missing")
        await self._validate_procedure_child_binding(procedure_binding, projection=projection)
        expected = self._canonical_identity_from_projection(
            child_task,
            child_attempt,
            canonical,
            projection,
            procedure_binding=procedure_binding,
        )
        async with self.session_provider() as db:
            linked = await self.repository.link_attempt_workflow_run(
                db,
                child_task.task_id,
                child_attempt.attempt_id,
                workflow_run_id=child_id,
                expected_revision=child_task.task_revision,
                board_fence=child_attempt.fencing_token,
                lease_owner=child_attempt.lease_owner or self.runner_id,
                workflow_projection=projection,
                expected_identity=expected,
                actor_principal_id=self.runner_id,
                actor_session_id=self.runner_session,
            )
        child_task = linked.task
        child_attempt = linked.attempt
        procedure_binding = self._build_procedure_child_binding(
            parent=parent,
            step=step,
            descriptor=descriptor,
            child_id=child_id,
            child_task=child_task,
            child_attempt=child_attempt,
            input_payload=canonical,
        )
        await self._validate_procedure_child_binding(procedure_binding, projection=projection)
        return {
            **dict(projection),
            "_procedure_binding": procedure_binding,
        }

    async def _execute_v2_browser_leaf(
        self,
        child_task: WorkBoardTask,
        child_attempt: WorkBoardAttempt,
        child: Mapping[str, Any],
        *,
        runtime_seconds: int,
    ) -> Mapping[str, Any]:
        from src.browser.task_lane import try_acquire_browser_task_lane
        from src.browser.task_runner import BrowserTaskInput, BrowserTaskRunner

        lane = try_acquire_browser_task_lane(settings.workspace_dir)
        if lane is None:
            return {"status": "blocked", "reason_code": "browser_slot_busy", "memory_status": "no_learning"}
        binding = child.get("_procedure_binding")
        if not isinstance(binding, ProcedureChildBinding):
            lane.release()
            return {"status": "blocked", "reason_code": "procedure_child_binding_invalid", "memory_status": "no_learning"}
        child_task = binding.child_task
        child_attempt = binding.child_attempt
        input_model = BrowserTaskInput.model_validate(dict(binding.input))
        admission_revision = int(binding.child_admission_task_revision)
        current_projection = await self.jobs.get_job(binding.child_job_id)
        await self._validate_procedure_child_binding(binding, projection=current_projection if isinstance(current_projection, Mapping) else None)
        runner = BrowserTaskRunner(
            jobs=self.jobs,
            runtime_controls=self._browser_assert_current,
            workspace_root=settings.workspace_dir,
        )
        started = False
        try:
            result = await runner.run(
                task_id=child_task.task_id,
                attempt_id=child_attempt.attempt_id,
                owner_principal_id=child_task.owner_principal_id,
                owner_session_id=child_task.owner_session_id,
                goal_id=child_task.goal_id,
                goal_revision=child_task.goal_revision,
                board_task_revision=child_task.task_revision,
                admission_board_task_revision=admission_revision,
                board_fencing_token=child_attempt.fencing_token,
                task_priority=int(child_task.priority),
                input_artifact_id=_text(child_task.input_artifact_id),
                input_artifact_digest=_text(child_task.typed_input_digest),
                inputs=input_model,
                runtime_seconds=max(1, min(int(runtime_seconds), 180)),
                effective_max_attempts=(await self._effective_browser_limits(child_task))[0],
                effective_max_outstanding_jobs=(await self._effective_browser_limits(child_task))[1],
                admission_only=False,
                durable_job_id=binding.child_job_id,
            )
            started = True
            latest = await self.jobs.get_job(binding.child_job_id)
            cleanup = _text(result.get("cleanup_status")) in {"cleanup_verified", "not_needed"}
            if _status(result) == "succeeded" and isinstance(latest, Mapping) and cleanup:
                proof = self._direct_readback({"status": "succeeded"}, latest, binding.child_job_id)
                if proof is not None:
                    await self._consume_v2_leaf_artifact(child_task)
                    await self._project_v2_child(child_task, child_attempt, latest, result, proof=proof)
                    return dict(result)
            await self._project_v2_child(child_task, child_attempt, latest or {}, result, proof=None)
            return dict(result)
        except Exception as exc:
            try:
                latest = await self.jobs.get_job(binding.child_job_id)
            except Exception:
                latest = None
            await self._project_v2_child(child_task, child_attempt, latest or {}, {"status": "blocked", "reason_code": _safe_error_code(exc)}, proof=None)
            return {"status": "blocked", "reason_code": _safe_error_code(exc), "memory_status": "no_learning"}
        finally:
            terminal_status: str | None = None
            try:
                terminal = await self.jobs.get_job(binding.child_job_id)
                terminal_status = _text(terminal.get("status")) if isinstance(terminal, Mapping) else None
            except Exception:
                # A missing durable projection after the browser has started
                # is itself uncertain. Keep the lane quarantined so a later
                # pass cannot overlap an effect whose terminal state is not
                # readable.
                terminal_status = "unknown_external_effect" if started else None
            if started and terminal_status in {"unknown_external_effect", "cost_liability"}:
                lane.quarantine(binding.child_job_id)
            else:
                lane.release()

    async def _execute_v2_calendar_leaf(
        self,
        child_task: WorkBoardTask,
        child_attempt: WorkBoardAttempt,
        child: Mapping[str, Any],
        *,
        runtime_seconds: int,
    ) -> Mapping[str, Any]:
        binding = child.get("_procedure_binding")
        if not isinstance(binding, ProcedureChildBinding):
            return {"status": "blocked", "reason_code": "procedure_child_binding_invalid", "memory_status": "no_learning"}
        child_task = binding.child_task
        child_attempt = binding.child_attempt
        canonical = dict(binding.input)
        job_id = binding.child_job_id
        await self._validate_procedure_child_binding(binding, projection=await self.jobs.get_job(job_id))
        queued = await self.jobs.queue_job(job_id, expected_revision=child.get("revision"))
        claimed = await self.jobs.claim_job(
            job_id,
            owner=self.runner_id,
            lease_seconds=max(1, min(int(runtime_seconds), 180)),
            expected_state="queued",
            expected_revision=queued.get("revision"),
            expected_fencing_token=queued.get("fencing_token") or (queued.get("lease") or {}).get("fencing_token"),
        )
        try:
            result = await self._execute_direct_adapter(
                child_task,
                child_attempt,
                canonical,
                runtime_seconds=max(1, min(int(runtime_seconds), 180)),
                admission_only=False,
                procedure_binding=binding,
            )
        except Exception as exc:
            code = _near_known_cost_failure(exc)
            if code is None:
                raise
            # As for a standalone card (#1159): the answer was paid for and not used. Close this step at
            # the lease it was claimed under, or it stays running and its blocked procedure cannot be closed.
            lease = _as_mapping(claimed.get("lease"))
            current = await self.jobs.get_job(job_id)
            await self.jobs.transition_job(
                job_id, "blocked", owner=self.runner_id, fencing_token=int(lease.get("fencing_token") or 0),
                expected_state="running", expected_revision=int((current or {}).get("revision") or 0), reason=code,
                result={"memory_status": "no_learning"},
                result_summary=_NOT_ADOPTED_SUMMARY)
            result = {"job_id": job_id, "status": "blocked", "reason_code": code, "memory_status": "no_learning"}
        latest = await self.jobs.get_job(job_id)
        await self._validate_procedure_child_binding(binding, projection=latest if isinstance(latest, Mapping) else None)
        proof = self._direct_readback(result, latest or {}, job_id)
        if proof is not None:
            await self._consume_v2_leaf_artifact(child_task)
        await self._project_v2_child(child_task, child_attempt, latest or {}, result, proof=proof)
        return dict(result)

    async def _consume_v2_leaf_artifact(self, task: WorkBoardTask) -> None:
        """Consume a native procedure leaf input exactly once after proof."""

        artifact_id = _text(task.input_artifact_id)
        if not artifact_id:
            raise BoardError("procedure_leaf_input_missing", "The native procedure leaf has no input artifact")
        from src.work_board.input_artifacts import (
            consume_input_artifact,
            read_input_artifact_metadata,
            resolve_input_artifact_for_task,
        )

        owner = WorkBoardOwner(
            principal_id=task.owner_principal_id,
            session_id=task.owner_session_id,
        )
        async with self.session_provider() as db:
            metadata = await read_input_artifact_metadata(db, owner, artifact_id=artifact_id)
            if metadata.state == "consumed":
                return
            resolved = await resolve_input_artifact_for_task(
                db,
                owner,
                artifact_id=artifact_id,
                goal_id=task.goal_id,
                goal_revision=int(task.goal_revision),
                capability_id=_text(task.capability_id),
                expected_task_id=task.task_id,
            )
            if resolved.row.bound_task_revision is None:
                raise BoardError("input_artifact_task_conflict", "The native procedure leaf input binding is incomplete")
            await consume_input_artifact(
                db,
                owner,
                task_id=task.task_id,
                task_revision=int(resolved.row.bound_task_revision),
                artifact_id=resolved.row.artifact_id,
            )

    async def _project_v2_child(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        projection: Mapping[str, Any],
        result: Mapping[str, Any],
        *,
        proof: Mapping[str, Any] | None,
    ) -> None:
        from src.runtime_plugins.board_worker_turns import BOARD_WORKER_REFUSALS
        status = _status(projection)
        if proof is not None and status == "succeeded":
            await self._project(
                task,
                attempt,
                board_revision=int(task.task_revision),
                status=WorkBoardStatus.done,
                outcome="verified",
                proof=proof,
                result_refs=[{"job_id": _text(projection.get("job_id")), "workflow_run_id": _text(projection.get("job_id")), "status": "succeeded", "verified": True}],
                artifact_refs=result.get("artifact_refs"),
            )
            return
        await self._project(
            task,
            attempt,
            board_revision=int(task.task_revision),
            status=WorkBoardStatus.blocked,
            outcome="unknown_effect" if status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES else "capability",
            block_kind="unknown_effect" if status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES else "capability",
            block_reason="reconcile_admission_binding" if status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES else _text(result.get("reason_code")) or "leaf_blocked",
            result_refs=[{"job_id": _text(projection.get("job_id")), "workflow_run_id": _text(projection.get("job_id")), "status": "unknown" if status in UNCERTAIN_EXTERNAL_EFFECT_STATUSES else "blocked", "reason_code": _text(result.get("reason_code")) or "leaf_blocked",
                **({"error_code": _text(result.get("detail"))[:128]} if result.get("reason_code") in BOARD_WORKER_REFUSALS else {})}],
        )


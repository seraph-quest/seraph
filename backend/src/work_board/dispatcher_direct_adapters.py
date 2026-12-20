"""Non-inference direct capability adapters and post-model receipt fencing helpers."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import Any, Callable, Mapping, NoReturn, cast
import uuid

from sqlmodel import col, select

from config.settings import settings
from src.auth.service import AuthFailure
from src.db.engine import get_session
from src.db.models import (
    CalendarPrepReceipt,
    Goal,
    WorkBoardAttempt,
    WorkBoardTask,
    WorkflowRunState,
)
from src.utils.clock import get_clock
from src.vault import decrypt
from src.work_board.communication_contracts import CommunicationPreparationBinding
from src.work_board.dispatcher_contracts import (
    ProcedureChildBinding,
    _WorkBoardDispatcherBase,
    _as_list,
    _as_mapping,
    _board_attempt_uuid,
    _load_json_mapping,
    _mapping_field,
    _now,
    _resolve_approval_repository,
    _resolve_authenticate_session,
    _status,
    _text,
)
from src.work_board.repository import BoardError, WorkBoardOwner, _utc_datetime

logger = logging.getLogger("src.work_board.dispatcher")


class DispatcherDirectAdaptersMixin(_WorkBoardDispatcherBase):
    """Non-inference direct adapters and Calendar meeting-prep receipt fencing."""

    async def _validate_communication_preparation_binding(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        capability_id: str,
        procedure_binding: ProcedureChildBinding | None,
        communication_binding: CommunicationPreparationBinding,
    ) -> None:
        from src.work_board.communication_preparation import (
            binding_authority, verify_preparation_binding,
            assert_current_preparation_policy,
        )
        if procedure_binding is not None or capability_id not in {"work.mail-reply-draft.v1", "calendar.meeting-prep.v1"}:
            raise BoardError("communication_source_kind_invalid", "Original Mail or Calendar source required", status_code=409)
        from src.work_board.general_task import digest as communication_digest
        assert_current_preparation_policy(communication_binding)
        async with get_session() as communication_db:
            await verify_preparation_binding(communication_db, communication_binding)
        if (communication_binding.source_task_id != task.task_id
            or communication_binding.source_attempt_id != attempt.attempt_id
            or communication_binding.capability_id != capability_id
            or communication_binding.source_choice_digest != communication_digest(dict(inputs))):
            raise BoardError("communication_original_source_task_changed", "Exact original source invocation required", status_code=409)

    async def _execute_direct_near_text(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.work_board.near_text_native import execute
        if not admission_only:
            current_task = asyncio.current_task()
            if current_task is not None:
                self._active_worker_tasks[(task.task_id, attempt.attempt_id)] = current_task
        try:
            return await execute(task,attempt,inputs,jobs=self.jobs,runner=self.runner_id,
                admission_only=admission_only,session_provider=self.session_provider)
        finally:
            if not admission_only:self._active_worker_tasks.pop((task.task_id,attempt.attempt_id),None)

    async def _execute_direct_opportunity_preference(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.work_board.opportunity_preference_native import execute
        if not admission_only:
            current_task = asyncio.current_task()
            if current_task is not None:
                self._active_worker_tasks[(task.task_id, attempt.attempt_id)] = current_task
        try:
            return await execute(task,attempt,inputs,jobs=self.jobs,runner=self.runner_id,
                admission_only=admission_only,session_provider=self.session_provider)
        finally:
            if not admission_only:
                self._active_worker_tasks.pop((task.task_id,attempt.attempt_id),None)

    async def _execute_direct_document_compare(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        runtime_seconds: int,
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.work_board.document_compare_native import execute
        if not admission_only:
            current_task = asyncio.current_task()
            if current_task is not None:
                self._active_worker_tasks[(task.task_id, attempt.attempt_id)] = current_task
        try:
            return await execute(task,attempt,inputs,jobs=self.jobs,runner=self.runner_id,
                deadline=_now()+timedelta(seconds=min(runtime_seconds,70)),admission_only=admission_only)
        finally:
            if not admission_only:self._active_worker_tasks.pop((task.task_id,attempt.attempt_id),None)

    async def _execute_direct_tool_package(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        runtime_seconds: int,
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.work_board.tool_package_native import execute
        if not admission_only:
            current_task = asyncio.current_task()
            if current_task is not None:
                self._active_worker_tasks[(task.task_id, attempt.attempt_id)] = current_task
        try:
            return await execute(task, attempt, inputs, jobs=self.jobs, runner=self.runner_id,
                deadline=_now()+timedelta(seconds=min(runtime_seconds,10)), admission_only=admission_only)
        finally:
            if not admission_only:
                self._active_worker_tasks.pop((task.task_id, attempt.attempt_id),None)

    async def _execute_direct_evidence_dossier(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        runtime_seconds: int,
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.work_board.pipelines import runtime_guard, validate_cpu_current, utc
        from src.work_board.pipeline_cpu import execute
        _row, operation = await runtime_guard(task, attempt=attempt, session_provider=self.session_provider)
        operation_deadline = utc(datetime.fromisoformat(operation["deadline_at"]))
        deadline = min(operation_deadline, _now() + timedelta(seconds=min(runtime_seconds, 30)))
        async def check_current(current_task, current_attempt, current_inputs):
            await validate_cpu_current(current_task, current_attempt, current_inputs, session_provider=self.session_provider)
        if not admission_only:
            current_task = asyncio.current_task()
            if current_task is not None:
                self._active_worker_tasks[(task.task_id, attempt.attempt_id)] = current_task
        try:
            return await execute(task, attempt, inputs, jobs=self.jobs, runner=self.runner_id,
                deadline=deadline, admission_only=admission_only, validate_current=check_current,
                session_provider=self.session_provider)
        finally:
            if not admission_only:
                self._active_worker_tasks.pop((task.task_id, attempt.attempt_id), None)

    async def _execute_direct_routine_v2(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        runtime_seconds: int,
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.workflows.procedure_v2_runtime import (
            ProcedureV2RuntimeError,
            procedure_v2_runtime,
        )

        # The singleton runtime is only an execution coordinator; the
        # dispatcher supplies the current owner-bound board/session seam
        # for this pass.  No public input can replace these server handles.
        procedure_v2_runtime.board_repository = self.repository
        procedure_v2_runtime.session_provider = self.session_provider
        setattr(procedure_v2_runtime, "board_lease_owner", self.runner_id)
        procedure_v2_runtime.runtime_controls = self._validate_v2_parent_current
        procedure_v2_runtime.replay_binding_verifier = self._validate_v2_replay_binding
        procedure_v2_runtime.leaf_admitters = {
            "browser.public-task.v1": self._admit_v2_browser_leaf,
            "calendar.meeting-prep.v1": self._admit_v2_calendar_leaf,
        }

        descriptor = await procedure_v2_runtime._resolve_descriptor(
            None,
            routine_id=_text(inputs["routine_id"]),
            version=int(inputs["version"]),
            owner_principal_id=task.owner_principal_id,
            owner_session_id=task.owner_session_id,
            goal_id=task.goal_id,
            expected_goal_revision=int(inputs["expected_goal_revision"]),
            parameters=raw_params if isinstance(raw_params := inputs.get("parameters"), Mapping) else inputs,
            invocation_uuid=_text(inputs["invocation_uuid"]),
        )

        parent_id, _ = procedure_v2_runtime._parent_identity(inputs, task.task_id, attempt.attempt_id)

        async def execute_leaf(step: Mapping[str, Any], resolved: Mapping[str, Any], child: Mapping[str, Any]) -> Mapping[str, Any]:
            current_parent = await procedure_v2_runtime.jobs.get_job(parent_id)
            if not isinstance(current_parent, Mapping):
                raise ProcedureV2RuntimeError("procedure_parent_missing")
            remaining_seconds = procedure_v2_runtime._remaining_seconds(current_parent)
            return await self._execute_v2_leaf_adapter(
                task,
                attempt,
                step,
                resolved,
                child,
                runtime_seconds=min(int(runtime_seconds), remaining_seconds),
            )

        if admission_only:
            return await procedure_v2_runtime.admit_parent(
                task=task,
                attempt=attempt,
                inputs=inputs,
                runtime_seconds=runtime_seconds,
                descriptor=descriptor,
            )
        projection = await self.jobs.get_job(parent_id)
        if not isinstance(projection, Mapping):
            return {
                "job_id": parent_id,
                "status": "blocked",
                "reason_code": "procedure_parent_missing",
                "recovery_action": "reconcile_admission_binding",
                "admission_only": False,
            }
        result = await procedure_v2_runtime.execute_parent(
            parent_id,
            descriptor=descriptor,
            context={"task_id": task.task_id, "attempt_id": attempt.attempt_id},
            leaf_executors={
                "guardian.research-watch.v1": execute_leaf,
                "browser.public-task.v1": execute_leaf,
                "calendar.meeting-prep.v1": execute_leaf,
            },
        )
        return {**dict(result), "job_id": parent_id, "admission_only": False}

    async def _execute_direct_research_watch(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        handoff_kwargs: Mapping[str, Any],
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.guardian.source_watch import source_watch_service

        occurrence = _board_attempt_uuid(attempt.attempt_id, task.task_id).hex
        return await source_watch_service.run_watch(
            _text(inputs["watch_id"]),
            occurrence_id=occurrence,
            expected_plan_revision=int(inputs["expected_plan_revision"]),
            expected_owner_session_id=task.owner_session_id,
            work_board_task_id=task.task_id,
            work_board_attempt_id=attempt.attempt_id,
            **handoff_kwargs,
            admit_only=admission_only,
        )

    async def _execute_direct_repo_change(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        runtime_seconds: int,
        board_binding: str,
        handoff_kwargs: Mapping[str, Any],
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.runtime_plugins.repository_seam import UNAVAILABLE_CODE as _REPO_UNAVAILABLE
        from src.runtime_plugins.repository_seam import repository_unavailable
        if repository_unavailable():
            # #1328: the repository seam is not active; the preview admits no job.
            return {"status": "blocked", "reason_code": _REPO_UNAVAILABLE,
                "recovery_action": "restore_repository_capability", "admission_only": False,
                "no_learning": True}
        from src.api.workflows import (
            RepoChangePreviewRequest,
            _preview_repo_change_for_operator,
            authenticate_repo_change_operator,
        )

        operator = await authenticate_repo_change_operator(
            task.owner_session_id,
            owner_principal_id=task.owner_principal_id,
        )
        request = RepoChangePreviewRequest(
            goal_id=task.goal_id,
            goal_revision=task.goal_revision,
            candidate_id=_text(inputs["candidate_id"]),
            idempotency_key=board_binding,
            evidence_refs=list(inputs.get("evidence_refs") or []),
            repository_path=_text(inputs["repository_path"]),
            patch_artifact_id=_text(inputs["patch_artifact_id"]),
            patch_sha256=_text(inputs["patch_sha256"]).lower(),
            allowed_paths=list(inputs["allowed_paths"]),
            test_args=list(inputs["test_args"]),
            priority=int(task.priority),
            deadline_seconds=max(30, min(int(runtime_seconds), 180)),
        )
        prepared = await _preview_repo_change_for_operator(
            request,
            operator,
            work_board_task_id=task.task_id,
            work_board_attempt_id=attempt.attempt_id,
            **handoff_kwargs,
        )
        # RepoChange preview admits/holds the durable approval and does
        # not start the sandbox.  Mark that effect-free phase so the
        # board links the immutable root before any later resume path.
        return {**prepared, "admission_only": admission_only}

    async def _execute_direct_github_followthrough(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        board_binding: str,
        handoff_kwargs: Mapping[str, Any],
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.runtime_plugins.github_seam import RECOVERY_ACTION as _GITHUB_RECOVERY
        from src.runtime_plugins.github_seam import UNAVAILABLE_CODE as _GITHUB_UNAVAILABLE
        from src.runtime_plugins.github_seam import available as _github_available
        if admission_only and not _github_available():
            # #1335: the GitHub seam is not active; no durable root is admitted.
            # A re-entry of an admitted root is an exact replay inside prepare;
            # the publication itself is decided inside prepare's insert.
            return {"status": "blocked", "reason_code": _GITHUB_UNAVAILABLE,
                "recovery_action": _GITHUB_RECOVERY, "admission_only": False,
                "no_learning": True}
        from src.extensions.github_followthrough import GitHubFollowthroughService, PrepareRequest

        attempt_uuid = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"seraph:work-board-attempt:{task.task_id}:{attempt.attempt_id}",
        )
        request = PrepareRequest(
            conversation_id=task.owner_session_id,
            goal_id=task.goal_id,
            goal_revision=task.goal_revision,
            dossier_artifact_id=_text(inputs["dossier_artifact_id"]),
            dossier_sha256=_text(inputs["dossier_sha256"]).lower(),
            connection_revision=int(inputs["connection_revision"]),
            action=_text(inputs["action"]),
            title=inputs.get("title"),
            body=_text(inputs["body"]),
            issue_number=inputs.get("issue_number"),
            idempotency_key=str(attempt_uuid),
        )
        external_mutation_granted = await self._current_github_consent(task)
        if not external_mutation_granted:
            if admission_only:
                raise BoardError(
                    "external_mutation_grant_required",
                    "The current GitHub owner session has no external mutation grant",
                    status_code=409,
                    reason_code="external_mutation_grant_required",
                    recovery_action="retry_after_prerequisite",
                )
            return {
                "status": "blocked",
                "reason_code": "external_mutation_grant_required",
                "recovery_action": "retry_after_prerequisite",
                "admission_only": False,
            }
        prepared = await GitHubFollowthroughService().prepare(
            owner_principal_id=task.owner_principal_id,
            owner_session_id=task.owner_session_id,
            external_mutation_granted=external_mutation_granted,
            work_board_idempotency_key=board_binding,
            work_board_task_id=task.task_id,
            request=request,
            **handoff_kwargs,
        )
        # GitHub prepare writes only the governed payload/approval
        # admission. Publication remains a separate approved route.
        return {**prepared, "admission_only": admission_only}

    async def _execute_direct_routine_v1(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        runtime_seconds: int,
        board_binding: str,
        handoff_kwargs: Mapping[str, Any],
        admission_only: bool,
    ) -> Mapping[str, Any]:
        from src.workflows.routines import (
            RoutineError,
            RoutineExecuteRequest,
            RoutineInvokeRequest,
            routine_service,
        )

        attempt_uuid = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"seraph:work-board-attempt:{task.task_id}:{attempt.attempt_id}",
        )
        request = RoutineInvokeRequest(
            version=int(inputs["version"]),
            expected_routine_revision=int(inputs["expected_routine_revision"]),
            goal_id=task.goal_id,
            expected_goal_revision=task.goal_revision,
            source_watch_id=_text(inputs["source_watch_id"]),
            expected_watch_revision=int(inputs["expected_watch_revision"]),
            invocation_uuid=str(attempt_uuid),
        )
        if admission_only:
            prepared = await routine_service.invoke(
                _text(inputs["routine_id"]),
                request,
                owner_principal_id=task.owner_principal_id,
                owner_session_id=task.owner_session_id,
                work_board_idempotency_key=board_binding,
                work_board_task_id=task.task_id,
                runtime_seconds=runtime_seconds,
                **handoff_kwargs,
            )
            # Routine invoke admits/holds its invocation approval. Child
            # capability steps execute only after that existing approval
            # path; this phase must not execute a child itself.
            return {**prepared, "admission_only": True}

        # The board link is already bound to this exact routine parent.
        # Read the durable root and approval instead of invoking again:
        # calling ``invoke`` here would only deduplicate the parent and
        # would leave an accepted approval unconsumed.  The routine
        # service remains the authority for approval fencing and child
        # admission through ``execute_invocation``.
        from src.workflows.routines import durable_job_repository

        expected_job_id = f"routine-invocation:{_text(inputs['routine_id'])}:{attempt_uuid}"
        job = await durable_job_repository.get_job(expected_job_id)
        if not isinstance(job, Mapping):
            return {
                "status": "blocked",
                "job_id": expected_job_id,
                "reason_code": "routine_invocation_binding_missing",
                "recovery_action": "reconcile_admission_binding",
                "admission_only": False,
            }
        owner = _as_mapping(job.get("owner"))
        authority = _as_mapping(job.get("declared_authority"))
        if (
            _text(job.get("job_id") or job.get("run_identity")) != expected_job_id
            or _text(job.get("job_kind")) != "routine_invocation"
            or _text(owner.get("principal_id")) != _text(task.owner_principal_id)
            or _text(owner.get("kind")) != "user"
            or _text(job.get("session_id") or job.get("operator_session_id")) != _text(task.owner_session_id)
            or _text(authority.get("routine_id")) != _text(inputs["routine_id"])
            or int(authority.get("routine_version") or 0) != int(inputs["version"])
            or int(authority.get("routine_revision") or 0) != int(inputs["expected_routine_revision"])
            or _text(authority.get("source_watch_id")) != _text(inputs["source_watch_id"])
            or int(authority.get("source_watch_revision") or 0) != int(inputs["expected_watch_revision"])
            or _text(authority.get("invocation_uuid")) != str(attempt_uuid)
            or _text(job.get("goal_id")) != _text(task.goal_id)
            or int(job.get("goal_revision") or 0) != int(task.goal_revision)
        ):
            return {
                "status": "blocked",
                "job_id": expected_job_id,
                "reason_code": "routine_invocation_binding_mismatch",
                "recovery_action": "reconcile_admission_binding",
                "admission_only": False,
            }
        approval_id = _text(authority.get("approval_id"))
        if not approval_id:
            return {
                "status": "blocked",
                "job_id": expected_job_id,
                "reason_code": "approval_not_current",
                "recovery_action": "approve_existing_run",
                "admission_only": False,
            }
        approval = await _resolve_approval_repository().get(approval_id)
        if approval is None:
            return {
                "status": "blocked",
                "job_id": expected_job_id,
                "approval_id": approval_id,
                "reason_code": "approval_not_current",
                "recovery_action": "approve_existing_run",
                "admission_only": False,
            }
        approval_details = _load_json_mapping(getattr(approval, "details_json", None))
        if (
            _text(getattr(approval, "owner_principal_id", None)) != _text(task.owner_principal_id)
            or _text(getattr(approval, "operator_session_id", None)) != _text(task.owner_session_id)
            or _text(approval_details.get("durable_job_id")) != expected_job_id
        ):
            return {
                "status": "blocked",
                "job_id": expected_job_id,
                "approval_id": approval_id,
                "reason_code": "approval_job_binding_mismatch",
                "recovery_action": "reconcile_admission_binding",
                "admission_only": False,
            }
        if _text(getattr(approval, "status", None)) != "approved":
            return {
                "status": "awaiting_approval" if _text(getattr(approval, "status", None)) in {"pending", "requested"} else "blocked",
                "job_id": expected_job_id,
                "approval_id": approval_id,
                "reason_code": "approval_not_current",
                "recovery_action": "approve_existing_run",
                "admission_only": False,
            }
        try:
            executed = await routine_service.execute_invocation(
                _text(inputs["routine_id"]),
                expected_job_id,
                RoutineExecuteRequest(
                    approval_id=approval_id,
                    expected_routine_revision=int(inputs["expected_routine_revision"]),
                ),
                owner_principal_id=task.owner_principal_id,
                owner_session_id=task.owner_session_id,
            )
        except RoutineError as exc:
            return {
                "status": "blocked",
                "job_id": expected_job_id,
                "approval_id": approval_id,
                "reason_code": exc.code,
                "recovery_action": "restore_prerequisite",
                "operator_visible": True,
                "learning": "no_learning",
                "admission_only": False,
            }
        return {
            **executed,
            "job_id": _text(executed.get("job_id")) or expected_job_id,
            "approval_id": approval_id,
            "admission_only": False,
        }

    async def _assert_calendar_meeting_prep_current(
        self,
        *,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        job_id: str,
        capability_id: str,
        calendar_id: str,
        input_digest: str,
        authority_digest: str,
        expected_calendar_authority: Any,
        persisted_datetime: Any,
        raise_calendar_guard_error: Callable[[str], NoReturn],
        procedure_binding: ProcedureChildBinding | None,
        communication_binding: CommunicationPreparationBinding | None,
    ) -> None:
        from src.work_board.communication_preparation import (
            assert_current_preparation_policy,
            verify_preparation_binding,
        )
        if communication_binding is not None:
            assert_current_preparation_policy(communication_binding)
        """Recheck every owner, board, root, and capability fence."""

        # The authentication row is checked separately from the
        # authenticated helper.  Following a replaced session would
        # otherwise allow a stale task session to continue under a
        # fresh principal, which is outside this immutable binding.
        try:
            operator = await _resolve_authenticate_session(task.owner_session_id, touch=False)
        except AuthFailure:
            if not (
                settings.deployment_environment == "test"
                and settings.operator_auth_allow_unauthenticated_tests
                and task.owner_session_id == "test-auth-bypass"
                and task.owner_principal_id == "operator:test-bypass"
            ):
                raise_calendar_guard_error("The authenticated Calendar session is unavailable")
            operator = None
        if operator is not None:
            if (
                _text(getattr(operator, "session_id", None)) != _text(task.owner_session_id)
                or _text(getattr(getattr(operator, "principal", None), "principal_id", None))
                != _text(task.owner_principal_id)
            ):
                raise_calendar_guard_error("The authenticated Calendar session owner changed")

        current_root = await self.jobs.get_job(job_id)
        if not isinstance(current_root, Mapping):
            raise_calendar_guard_error("The Calendar durable root is unavailable")
        if procedure_binding is not None:
            # A Calendar child carries the parent's immutable fence,
            # but the root projection is only an index.  Re-read the
            # canonical procedure parent before every provider/model
            # boundary so cancellation, lease reclaim, Goal drift,
            # routine/package revocation, or deadline expiry cannot
            # be hidden by an otherwise unchanged child projection.
            if not await self._validate_v2_parent_current(
                routine_parent_job_id=procedure_binding.parent_job_id,
                routine_parent_fencing_token=int(procedure_binding.parent_fencing_token),
            ):
                raise_calendar_guard_error("The Calendar procedure parent authority changed")
        root_owner = _as_mapping(current_root.get("owner"))
        root_lease = _as_mapping(current_root.get("lease"))
        root_authority = _as_mapping(current_root.get("declared_authority"))
        expected_authority = expected_calendar_authority()
        root_lineage_ok = (
            (
                _text(current_root.get("root_run_identity")) == procedure_binding.parent_job_id
                and _text(current_root.get("parent_run_identity")) == procedure_binding.parent_job_id
                and _text(current_root.get("parent_job_id")) == procedure_binding.parent_job_id
                and int(current_root.get("parent_fencing_token") or 0) == procedure_binding.parent_fencing_token
            )
            if procedure_binding is not None
            else (
                _text(current_root.get("root_run_identity")) == job_id
                and not _text(current_root.get("parent_run_identity"))
                and not _text(current_root.get("parent_job_id"))
            )
        )
        if communication_binding is not None:
            async with get_session() as communication_db:
                source_run = await communication_db.scalar(select(WorkflowRunState).where(WorkflowRunState.run_identity == job_id).execution_options(populate_existing=True))
                await verify_preparation_binding(communication_db, communication_binding, source_run=source_run)
            root_lineage_ok = (
                _text(current_root.get("root_run_identity")) == communication_binding.native.parent_job_id
                and _text(current_root.get("parent_run_identity")) == communication_binding.native.invocation_id
                and _text(current_root.get("parent_job_id")) == communication_binding.native.invocation_id
                and int(current_root.get("parent_fencing_token") or 0) == communication_binding.child_fence
            )
        root_identity_ok = (
            _text(current_root.get("job_id") or current_root.get("run_identity")) == job_id
            and _text(current_root.get("job_kind")) == "calendar_meeting_prep"
            and _text(current_root.get("capability_version")) == "1"
            and _text(root_owner.get("kind")) == "user"
            and _text(root_owner.get("principal_id")) == _text(task.owner_principal_id)
            and _text(current_root.get("session_id")) == _text(task.owner_session_id)
            and _text(current_root.get("operator_session_id")) == _text(task.owner_session_id)
            and _text(current_root.get("goal_id")) == _text(task.goal_id)
            and int(current_root.get("goal_revision") or 0) == int(task.goal_revision)
            and _text(current_root.get("input_digest")) == input_digest
            and _text(current_root.get("run_fingerprint")) == input_digest
            and _text(current_root.get("authority_digest")) == authority_digest
            and all(root_authority.get(key) == value for key, value in expected_authority.items())
            and root_lineage_ok
            and _status(current_root) == "running"
            and _text(root_lease.get("owner")) == _text(self.runner_id)
            and int(root_lease.get("fencing_token") or 0) > 0
            and persisted_datetime(root_lease.get("expires_at")) is not None
            and persisted_datetime(root_lease.get("expires_at")) > get_clock().now(timezone.utc)
            and persisted_datetime(current_root.get("deadline_at")) is not None
            and persisted_datetime(current_root.get("deadline_at")) > get_clock().now(timezone.utc)
        )
        if not root_identity_ok:
            raise_calendar_guard_error("The Calendar durable root authority changed")

        async with get_session() as guard_db:
            from src.db.models import (
                CalendarEventBinding,
                CalendarReadConsent,
                GoogleServiceConnection,
                OperatorSession,
            )

            session_row = await guard_db.get(OperatorSession, task.owner_session_id)
            now = get_clock().now(timezone.utc)
            if session_row is None:
                if not (
                    settings.deployment_environment == "test"
                    and settings.operator_auth_allow_unauthenticated_tests
                    and task.owner_session_id == "test-auth-bypass"
                ):
                    raise_calendar_guard_error("The authenticated Calendar session row is unavailable")
            elif (
                session_row.revoked_at is not None
                or _utc_datetime(session_row.idle_expires_at) <= now
                or _utc_datetime(session_row.absolute_expires_at) <= now
            ):
                raise_calendar_guard_error("The authenticated Calendar session has expired or was revoked")

            current_task = (
                await guard_db.execute(
                    select(WorkBoardTask).where(
                        WorkBoardTask.task_id == task.task_id,
                        WorkBoardTask.owner_principal_id == task.owner_principal_id,
                        WorkBoardTask.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none()
            current_attempt = (
                await guard_db.execute(
                    select(WorkBoardAttempt).where(
                        WorkBoardAttempt.attempt_id == attempt.attempt_id,
                        WorkBoardAttempt.task_id == task.task_id,
                    )
                )
            ).scalar_one_or_none()
            if current_task is None or current_attempt is None:
                raise_calendar_guard_error("The Calendar board attempt is unavailable")
            task_status = _text(getattr(current_task.status, "value", current_task.status))
            if (
                task_status != "running"
                or int(current_task.task_revision or 0) != int(task.task_revision or 0)
                or _text(current_task.capability_id) != capability_id
                or _text(current_task.input_artifact_id) != _text(task.input_artifact_id)
                or _text(current_task.goal_id) != _text(task.goal_id)
                or int(current_task.goal_revision or 0) != int(task.goal_revision or 0)
            ):
                raise_calendar_guard_error("The Calendar board task authority changed")
            if (
                _text(current_attempt.workflow_run_id) != job_id
                or _text(current_attempt.lease_owner) != _text(self.runner_id)
                or int(current_attempt.fencing_token or 0) <= 0
                or current_attempt.ended_at is not None
                or current_attempt.cancel_requested_at is not None
                or current_attempt.lease_expires_at is None
                or _utc_datetime(current_attempt.lease_expires_at) <= now
            ):
                raise_calendar_guard_error("The Calendar board attempt lease or fence changed")

            goal = (
                await guard_db.execute(
                    select(Goal).where(
                        Goal.id == task.goal_id,
                        Goal.owner_principal_id == task.owner_principal_id,
                        Goal.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none()
            goal_status = _text(getattr(getattr(goal, "status", None), "value", getattr(goal, "status", None)))
            if (
                goal is None
                or goal_status != "active"
                or int(goal.revision or 0) != int(task.goal_revision or 0)
            ):
                raise_calendar_guard_error("The Calendar goal authority changed")

            from src.work_board.input_artifacts import resolve_input_artifact_for_task

            try:
                resolved_artifact = await resolve_input_artifact_for_task(
                    guard_db,
                    WorkBoardOwner(
                        principal_id=task.owner_principal_id,
                        session_id=task.owner_session_id,
                    ),
                    artifact_id=_text(task.input_artifact_id),
                    goal_id=task.goal_id,
                    goal_revision=int(task.goal_revision),
                    capability_id=capability_id,
                    expected_task_id=task.task_id,
                    now=now,
                )
            except Exception as exc:
                logger.debug("calendar input artifact guard failed: %s", type(exc).__name__)
                raise_calendar_guard_error("The Calendar input artifact is no longer executable")
            input_row = resolved_artifact.row
            if (
                input_row.state != "bound"
                or _text(input_row.bound_task_id) != _text(task.task_id)
                or _text(input_row.payload_sha256) != _text(task.typed_input_digest)
                or int(input_row.size_bytes or 0) > 64 * 1024
            ):
                raise_calendar_guard_error("The Calendar input artifact binding changed")

            current_binding = (
                await guard_db.execute(
                    select(CalendarEventBinding).where(
                        CalendarEventBinding.event_binding_id == _text(inputs.get("event_binding_id")),
                        CalendarEventBinding.owner_principal_id == task.owner_principal_id,
                        CalendarEventBinding.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none()
            current_consent = (
                await guard_db.execute(
                    select(CalendarReadConsent).where(
                        CalendarReadConsent.consent_id == _text(inputs.get("consent_id")),
                        CalendarReadConsent.owner_principal_id == task.owner_principal_id,
                        CalendarReadConsent.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none()
            current_connection = (
                await guard_db.execute(
                    select(GoogleServiceConnection).where(
                        col(GoogleServiceConnection.connection_id) == _text(current_binding.connection_id),
                        GoogleServiceConnection.owner_principal_id == task.owner_principal_id,
                        GoogleServiceConnection.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none() if current_binding is not None else None
            if current_binding is not None and current_consent is not None and current_connection is not None:
                if (
                    current_binding.state != "selected"
                    or current_binding.connection_id != current_connection.connection_id
                    or current_binding.connection_id != current_consent.connection_id
                    or current_binding.consent_id != current_consent.consent_id
                    or int(current_binding.connection_revision or 0) != int(current_connection.revision or 0)
                    or int(current_binding.consent_revision or 0) != int(current_consent.revision or 0)
                ):
                    raise_calendar_guard_error("Calendar event binding authority changed")
                try:
                    current_consent_calendar_id = decrypt(current_consent.calendar_id)
                except Exception:
                    raise_calendar_guard_error("The Calendar consent identity is unavailable")
                if current_consent_calendar_id != calendar_id:
                    raise_calendar_guard_error("The Calendar consent identity changed")
            if (
                current_binding is None
                or current_consent is None
                or current_connection is None
                or current_binding.revision != int(inputs.get("expected_event_binding_revision") or 0)
                or current_binding.event_revision != _text(inputs.get("event_revision"))
                or current_binding.calendar_list_revision != _text(inputs.get("calendar_list_revision"))
                or current_consent.revision != int(inputs.get("expected_consent_revision") or 0)
                or current_connection.revision != int(inputs.get("expected_connection_revision") or 0)
                or current_consent.state != "active"
                or current_connection.state != "active"
                or _utc_datetime(current_consent.expires_at) <= get_clock().now(timezone.utc)
                or current_consent.goal_id != task.goal_id
                or int(current_consent.goal_revision or 0) != int(task.goal_revision or 0)
                or current_consent.allow_remote_model is not True
                or current_consent.connection_id != current_connection.connection_id
                or int(current_consent.connection_revision or 0) != int(current_connection.revision or 0)
                ):
                raise_calendar_guard_error("Calendar authorization or event binding changed")

    async def _finalize_calendar_meeting_prep_receipt(
        self,
        *,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        job_id: str,
        capability_id: str,
        calendar_id: str,
        connection: Any,
        consent: Any,
        result: Mapping[str, Any],
        effective_route: Mapping[str, Any] | None,
        related_sources: Any,
        related_bindings: list[Any],
        input_digest: str,
        authority_digest: str,
        expected_calendar_authority: Any,
        persisted_datetime: Any,
        assert_calendar_current: Any,
        procedure_binding: ProcedureChildBinding | None,
        communication_binding: CommunicationPreparationBinding | None,
    ) -> Mapping[str, Any]:
        from src.db.models import (
            CalendarEventBinding,
            CalendarReadConsent,
            GoogleServiceConnection,
        )
        from src.integrations.google_calendar import (
            CalendarIntegrationError,
            calendar_artifact_path_for_job,
            read_calendar_result_bytes,
            write_calendar_result_bytes,
        )
        from src.work_board.communication_preparation import verify_preparation_binding
        await assert_calendar_current()
        local_output = {**result["output"], **({"related_sources": related_sources} if related_sources else {})}
        output = json.dumps(local_output, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        artifact_relative = calendar_artifact_path_for_job(job_id)
        write_calendar_result_bytes(artifact_relative, output.encode("utf-8"), workspace_root=settings.workspace_dir)
        verified_bytes = read_calendar_result_bytes(artifact_relative, workspace_root=settings.workspace_dir)
        if verified_bytes != output.encode("utf-8"):
            raise CalendarIntegrationError(
                "calendar_artifact_readback_failed",
                "Calendar preparation artifact could not be verified",
                status_code=503,
                recovery_action="reconcile_existing_preparation",
            )
        await assert_calendar_current()
        latest = await self.jobs.get_job(job_id)
        lease = _mapping_field(latest, "lease")
        lease_owner = _text(lease.get("owner")) or self.runner_id
        fence = int(lease.get("fencing_token") or 0)
        artifact_receipt = await self.jobs.record_artifact(job_id, file_path=artifact_relative, artifact_type="calendar_meeting_prep_result", owner=lease_owner, fencing_token=fence, expected_revision=int(latest.get("revision") or 0))
        latest = artifact_receipt
        await assert_calendar_current()
        calendar_readback_id = f"calendar-readback:{uuid.uuid4().hex}"
        artifact_sha256 = hashlib.sha256(verified_bytes).hexdigest()
        readback = await self.jobs.record_readback(
            job_id,
            target_path=artifact_relative,
            status="succeeded",
            effect_type="calendar_meeting_prep_result",
            target_digest=artifact_sha256,
            content_sha256=artifact_sha256,
            readback_id=calendar_readback_id,
            verified_at=get_clock().now(timezone.utc).isoformat().replace("+00:00", "Z"),
            details={"verified": True, "memory_status": "no_learning"},
            owner=lease_owner,
            fencing_token=fence,
            expected_revision=int(latest.get("revision") or 0),
        )
        latest = readback
        await assert_calendar_current()
        artifact_refs = latest.get("artifacts", []) if isinstance(latest, Mapping) else []
        artifact_ref = next((item for item in reversed(artifact_refs) if isinstance(item, Mapping) and _text(item.get("artifact_type")) == "calendar_meeting_prep_result"), {}) if isinstance(artifact_refs, list) else {}
        readback_id = calendar_readback_id
        # Persist the capability-specific receipt after the artifact and
        # verified readback exist, but before the durable root is marked
        # succeeded.  ``verified`` is an intermediate local state: a
        # later terminal CAS failure leaves the row inspectable without
        # claiming that the job completed.
        async with get_session() as receipt_db:
            receipt = CalendarPrepReceipt(
                    owner_principal_id=task.owner_principal_id,
                    owner_session_id=task.owner_session_id,
                    task_id=task.task_id,
                    attempt_id=attempt.attempt_id,
                    durable_job_id=job_id,
                    goal_id=task.goal_id,
                    goal_revision=int(task.goal_revision),
                    connection_id=_text(connection.connection_id),
                    connection_revision=int(connection.revision),
                    consent_id=_text(consent.consent_id),
                    consent_revision=int(consent.revision),
                    event_binding_id=_text(inputs.get("event_binding_id")),
                    event_key=_text(result.get("event_key")),
                    event_revision_read_1=_text(result.get("event_revision")),
                    event_revision_read_2=_text(result.get("event_revision")),
                    calendar_list_revision=_text(inputs.get("calendar_list_revision")),
                    read_1_json=json.dumps(result.get("read_1", {}), ensure_ascii=True, sort_keys=True, separators=(",", ":")),
                    read_2_json=json.dumps(result.get("read_2", {}), ensure_ascii=True, sort_keys=True, separators=(",", ":")),
                    effective_route_json=json.dumps(effective_route or {}, ensure_ascii=True, sort_keys=True, separators=(",", ":")),
                    output_json=output,
                    artifact_id=_text(artifact_ref.get("artifact_id")) or None,
                    file_path=_text(artifact_ref.get("file_path")) or artifact_relative,
                    content_sha256=artifact_sha256,
                    readback_id=readback_id,
                    status="verified",
                    memory_status="no_learning",
                    expires_at=_utc_datetime(consent.expires_at),
            )
            receipt_db.add(receipt)
            await receipt_db.flush()
            receipt_id = receipt.receipt_id

        async def assert_calendar_terminal_current(terminal_db: Any, terminal_run: Any) -> None:
            """Fence Calendar authority in the same transaction as root CAS.

            The preceding guard protects each external boundary, but a
            consent/session revoke can still arrive between that read and
            the durable terminal transition.  This callback is invoked by
            ``transition_job`` after it has acquired SQLite's writer lock
            and before its succeeded CAS, so the root cannot become
            terminal from a stale Calendar graph.
            """

            def reject() -> NoReturn:
                raise CalendarIntegrationError(
                    "calendar_reconciliation_required",
                    "Calendar authority changed before terminal settlement",
                    status_code=409,
                    recovery_action="reconcile_external_effect",
                )

            now = get_clock().now(timezone.utc)
            root_authority = _load_json_mapping(getattr(terminal_run, "declared_authority_json", None))
            expected_authority = expected_calendar_authority()
            terminal_root_lineage_ok = (
                (
                    _text(getattr(terminal_run, "root_run_identity", None)) == procedure_binding.parent_job_id
                    and _text(getattr(terminal_run, "parent_run_identity", None)) == procedure_binding.parent_job_id
                    and _text(getattr(terminal_run, "parent_job_id", None)) == procedure_binding.parent_job_id
                    and int(getattr(terminal_run, "parent_fencing_token", 0) or 0) == procedure_binding.parent_fencing_token
                )
                if procedure_binding is not None
                else (
                    _text(getattr(terminal_run, "root_run_identity", None)) == job_id
                    and not _text(getattr(terminal_run, "parent_run_identity", None))
                    and not _text(getattr(terminal_run, "parent_job_id", None))
                )
            )
            if communication_binding is not None:
                await verify_preparation_binding(terminal_db, communication_binding, source_run=terminal_run)
                terminal_root_lineage_ok = (
                    _text(terminal_run.root_run_identity) == communication_binding.native.parent_job_id
                    and _text(terminal_run.parent_run_identity) == communication_binding.native.invocation_id
                    and _text(terminal_run.parent_job_id) == communication_binding.native.invocation_id
                    and int(terminal_run.parent_fencing_token or 0) == communication_binding.child_fence
                )
            root_lease_expires = persisted_datetime(getattr(terminal_run, "lease_expires_at", None))
            root_deadline = persisted_datetime(getattr(terminal_run, "deadline_at", None))
            if not (
                _text(getattr(terminal_run, "run_identity", None)) == job_id
                and terminal_root_lineage_ok
                and _text(getattr(terminal_run, "status", None)) == "running"
                and _text(getattr(terminal_run, "owner_kind", None)) == "user"
                and _text(getattr(terminal_run, "owner_principal_id", None)) == _text(task.owner_principal_id)
                and _text(getattr(terminal_run, "session_id", None)) == _text(task.owner_session_id)
                and _text(getattr(terminal_run, "operator_session_id", None)) == _text(task.owner_session_id)
                and _text(getattr(terminal_run, "goal_id", None)) == _text(task.goal_id)
                and int(getattr(terminal_run, "goal_revision", 0) or 0) == int(task.goal_revision)
                and _text(getattr(terminal_run, "input_digest", None)) == input_digest
                and _text(getattr(terminal_run, "run_fingerprint", None)) == input_digest
                and _text(getattr(terminal_run, "authority_digest", None)) == authority_digest
                and root_authority == expected_authority
                and _text(getattr(terminal_run, "lease_owner", None)) == _text(lease_owner)
                and int(getattr(terminal_run, "fencing_token", 0) or 0) == int(fence)
                and root_lease_expires is not None
                and root_lease_expires > now
                and root_deadline is not None
                and root_deadline > now
            ):
                reject()

            from src.db.models import (
                CalendarEventBinding,
                CalendarReadConsent,
                GoogleServiceConnection,
                OperatorSession,
            )

            session_row = await terminal_db.get(OperatorSession, task.owner_session_id)
            if session_row is None:
                if not (
                    settings.deployment_environment == "test"
                    and settings.operator_auth_allow_unauthenticated_tests
                    and task.owner_session_id == "test-auth-bypass"
                    and task.owner_principal_id == "operator:test-bypass"
                ):
                    reject()
            elif (
                session_row.revoked_at is not None
                or _utc_datetime(session_row.idle_expires_at) <= now
                or _utc_datetime(session_row.absolute_expires_at) <= now
            ):
                reject()

            terminal_task = (
                await terminal_db.execute(
                    select(WorkBoardTask).where(
                        WorkBoardTask.task_id == task.task_id,
                        WorkBoardTask.owner_principal_id == task.owner_principal_id,
                        WorkBoardTask.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none()
            terminal_attempt = (
                await terminal_db.execute(
                    select(WorkBoardAttempt).where(
                        WorkBoardAttempt.attempt_id == attempt.attempt_id,
                        WorkBoardAttempt.task_id == task.task_id,
                    )
                )
            ).scalar_one_or_none()
            if terminal_task is None or terminal_attempt is None:
                reject()
            if (
                _text(getattr(terminal_task.status, "value", terminal_task.status)) != "running"
                or int(terminal_task.task_revision or 0) != int(task.task_revision or 0)
                or _text(terminal_task.capability_id) != capability_id
                or _text(terminal_task.input_artifact_id) != _text(task.input_artifact_id)
                or _text(terminal_task.goal_id) != _text(task.goal_id)
                or int(terminal_task.goal_revision or 0) != int(task.goal_revision or 0)
                or _text(terminal_attempt.workflow_run_id) != job_id
                or _text(terminal_attempt.lease_owner) != _text(lease_owner)
                or int(terminal_attempt.fencing_token or 0) != int(attempt.fencing_token or 0)
                or terminal_attempt.ended_at is not None
                or terminal_attempt.cancel_requested_at is not None
                or terminal_attempt.lease_expires_at is None
                or _utc_datetime(terminal_attempt.lease_expires_at) <= now
            ):
                reject()

            terminal_goal = (
                await terminal_db.execute(
                    select(Goal).where(
                        Goal.id == task.goal_id,
                        Goal.owner_principal_id == task.owner_principal_id,
                        Goal.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none()
            if (
                terminal_goal is None
                or _text(getattr(terminal_goal.status, "value", terminal_goal.status)) != "active"
                or int(terminal_goal.revision or 0) != int(task.goal_revision or 0)
            ):
                reject()

            from src.work_board.input_artifacts import resolve_input_artifact_for_task

            try:
                resolved_artifact = await resolve_input_artifact_for_task(
                    terminal_db,
                    WorkBoardOwner(
                        principal_id=task.owner_principal_id,
                        session_id=task.owner_session_id,
                    ),
                    artifact_id=_text(task.input_artifact_id),
                    goal_id=task.goal_id,
                    goal_revision=int(task.goal_revision),
                    capability_id=capability_id,
                    expected_task_id=task.task_id,
                    now=now,
                )
            except Exception:
                reject()
            input_row = resolved_artifact.row
            if (
                input_row.state != "bound"
                or _text(input_row.bound_task_id) != _text(task.task_id)
                or _text(input_row.payload_sha256) != _text(task.typed_input_digest)
                or int(input_row.size_bytes or 0) > 64 * 1024
            ):
                reject()

            current_binding = (
                await terminal_db.execute(
                    select(CalendarEventBinding).where(
                        CalendarEventBinding.event_binding_id == _text(inputs.get("event_binding_id")),
                        CalendarEventBinding.owner_principal_id == task.owner_principal_id,
                        CalendarEventBinding.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none()
            current_consent = (
                await terminal_db.execute(
                    select(CalendarReadConsent).where(
                        CalendarReadConsent.consent_id == _text(inputs.get("consent_id")),
                        CalendarReadConsent.owner_principal_id == task.owner_principal_id,
                        CalendarReadConsent.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none()
            current_connection = (
                await terminal_db.execute(
                    select(GoogleServiceConnection).where(
                        col(GoogleServiceConnection.connection_id) == _text(current_binding.connection_id),
                        GoogleServiceConnection.owner_principal_id == task.owner_principal_id,
                        GoogleServiceConnection.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none() if current_binding is not None else None
            if current_binding is not None and current_consent is not None and current_connection is not None:
                if (
                    current_binding.state != "selected"
                    or current_binding.connection_id != current_connection.connection_id
                    or current_binding.connection_id != current_consent.connection_id
                    or current_binding.consent_id != current_consent.consent_id
                    or int(current_binding.connection_revision or 0) != int(current_connection.revision or 0)
                    or int(current_binding.consent_revision or 0) != int(current_consent.revision or 0)
                ):
                    reject()
                try:
                    current_consent_calendar_id = decrypt(current_consent.calendar_id)
                except Exception:
                    reject()
                if current_consent_calendar_id != calendar_id:
                    reject()
            if (
                current_binding is None
                or current_consent is None
                or current_connection is None
                or current_binding.revision != int(inputs.get("expected_event_binding_revision") or 0)
                or current_binding.event_revision != _text(inputs.get("event_revision"))
                or current_binding.calendar_list_revision != _text(inputs.get("calendar_list_revision"))
                or current_consent.revision != int(inputs.get("expected_consent_revision") or 0)
                or current_connection.revision != int(inputs.get("expected_connection_revision") or 0)
                or current_consent.state != "active"
                or current_connection.state != "active"
                or _utc_datetime(current_consent.expires_at) <= now
                or current_consent.goal_id != task.goal_id
                or int(current_consent.goal_revision or 0) != int(task.goal_revision or 0)
                or current_consent.allow_remote_model is not True
                or current_consent.connection_id != current_connection.connection_id
                or int(current_consent.connection_revision or 0) != int(current_connection.revision or 0)
            ):
                reject()

            if related_bindings:
                await self.connection_sync_runtime.assert_task_bindings(terminal_db, WorkBoardOwner(principal_id=task.owner_principal_id, session_id=task.owner_session_id), related_bindings)
            persisted_receipt = await terminal_db.get(CalendarPrepReceipt, receipt_id)
            if (
                persisted_receipt is None
                or persisted_receipt.status != "verified"
                or persisted_receipt.owner_principal_id != task.owner_principal_id
                or persisted_receipt.owner_session_id != task.owner_session_id
                or persisted_receipt.task_id != task.task_id
                or persisted_receipt.attempt_id != attempt.attempt_id
                or persisted_receipt.durable_job_id != job_id
                or persisted_receipt.goal_id != task.goal_id
                or int(persisted_receipt.goal_revision or 0) != int(task.goal_revision or 0)
                or persisted_receipt.connection_id != current_connection.connection_id
                or int(persisted_receipt.connection_revision or 0) != int(current_connection.revision or 0)
                or persisted_receipt.consent_id != current_consent.consent_id
                or int(persisted_receipt.consent_revision or 0) != int(current_consent.revision or 0)
                or persisted_receipt.event_binding_id != current_binding.event_binding_id
                or not _text(persisted_receipt.readback_id)
                or not _text(persisted_receipt.content_sha256)
                or persisted_receipt.memory_status != "no_learning"
            ):
                reject()
            terminal_artifact = read_calendar_result_bytes(
                artifact_relative,
                workspace_root=settings.workspace_dir,
            )
            if (
                terminal_artifact is None
                or hashlib.sha256(terminal_artifact).hexdigest()
                != _text(persisted_receipt.content_sha256).lower()
            ):
                reject()

        finished = await self.jobs.transition_job(
            job_id,
            "succeeded",
            owner=lease_owner,
            fencing_token=fence,
            expected_revision=int(latest.get("revision") or 0),
            reason="calendar_prep_verified",
            terminal_authority_check=assert_calendar_terminal_current,
        )
        if not isinstance(finished, Mapping) or _status(finished) != "succeeded":
            raise CalendarIntegrationError(
                "calendar_reconciliation_required",
                "The Calendar durable root did not reach a verified terminal state",
                status_code=409,
                recovery_action="reconcile_external_effect",
            )
        # The capability receipt is promoted only after a fresh read of the
        # terminal root and every owner/goal/event fence.  A prior
        # pre-CAS guard alone cannot prove that the authority remained
        # current while the root transition committed.
        async with get_session() as receipt_db:
            from src.db.models import OperatorSession, WorkflowRunState

            persisted = await receipt_db.get(CalendarPrepReceipt, receipt_id)
            terminal_root = (
                await receipt_db.execute(
                    select(WorkflowRunState).where(
                        WorkflowRunState.run_identity == job_id,
                    )
                )
            ).scalar_one_or_none()
            terminal_task = (
                await receipt_db.execute(
                    select(WorkBoardTask).where(
                        WorkBoardTask.task_id == task.task_id,
                        WorkBoardTask.owner_principal_id == task.owner_principal_id,
                        WorkBoardTask.owner_session_id == task.owner_session_id,
                    )
                )
            ).scalar_one_or_none()
            terminal_attempt = (
                await receipt_db.execute(
                    select(WorkBoardAttempt).where(
                        WorkBoardAttempt.attempt_id == attempt.attempt_id,
                        WorkBoardAttempt.task_id == task.task_id,
                    )
                )
            ).scalar_one_or_none()
            terminal_goal = (
                await receipt_db.execute(
                    select(Goal).where(
                        Goal.id == task.goal_id,
                        Goal.owner_principal_id == task.owner_principal_id,
                        Goal.owner_session_id == task.owner_session_id,
                        Goal.revision == int(task.goal_revision),
                        Goal.status == "active",
                    )
                )
            ).scalar_one_or_none()
            terminal_binding = (
                await receipt_db.execute(
                    select(CalendarEventBinding).where(
                        CalendarEventBinding.event_binding_id == _text(inputs.get("event_binding_id")),
                        CalendarEventBinding.owner_principal_id == task.owner_principal_id,
                        CalendarEventBinding.owner_session_id == task.owner_session_id,
                        CalendarEventBinding.revision == int(inputs.get("expected_event_binding_revision") or 0),
                        CalendarEventBinding.event_revision == _text(inputs.get("event_revision")),
                        CalendarEventBinding.calendar_list_revision == _text(inputs.get("calendar_list_revision")),
                    )
                )
            ).scalar_one_or_none()
            terminal_consent = (
                await receipt_db.execute(
                    select(CalendarReadConsent).where(
                        CalendarReadConsent.consent_id == _text(inputs.get("consent_id")),
                        CalendarReadConsent.owner_principal_id == task.owner_principal_id,
                        CalendarReadConsent.owner_session_id == task.owner_session_id,
                        CalendarReadConsent.revision == int(inputs.get("expected_consent_revision") or 0),
                        CalendarReadConsent.goal_id == task.goal_id,
                        CalendarReadConsent.goal_revision == int(task.goal_revision),
                        col(CalendarReadConsent.allow_remote_model).is_(True),
                        CalendarReadConsent.state == "active",
                    )
                )
            ).scalar_one_or_none()
            terminal_connection = (
                await receipt_db.execute(
                    select(GoogleServiceConnection).where(
                        GoogleServiceConnection.connection_id == _text(connection.connection_id),
                        GoogleServiceConnection.owner_principal_id == task.owner_principal_id,
                        GoogleServiceConnection.owner_session_id == task.owner_session_id,
                        GoogleServiceConnection.revision == int(inputs.get("expected_connection_revision") or 0),
                        GoogleServiceConnection.state == "active",
                    )
                )
            ).scalar_one_or_none()
            terminal_calendar_matches = False
            if terminal_consent is not None:
                try:
                    terminal_calendar_matches = decrypt(terminal_consent.calendar_id) == calendar_id
                except Exception:
                    terminal_calendar_matches = False
            terminal_session = await receipt_db.get(OperatorSession, task.owner_session_id)
            now = get_clock().now(timezone.utc)
            terminal_session_ok = bool(
                terminal_session is not None
                and terminal_session.revoked_at is None
                and _utc_datetime(terminal_session.idle_expires_at) > now
                and _utc_datetime(terminal_session.absolute_expires_at) > now
            ) or bool(
                settings.deployment_environment == "test"
                and settings.operator_auth_allow_unauthenticated_tests
                and task.owner_session_id == "test-auth-bypass"
                and task.owner_principal_id == "operator:test-bypass"
            )
            terminal_task_status = _text(
                getattr(getattr(terminal_task, "status", None), "value", getattr(terminal_task, "status", None))
            )
            terminal_board_ok = bool(
                terminal_task is not None
                and terminal_task_status == "running"
                and int(terminal_task.task_revision or 0) == int(task.task_revision or 0)
                and _text(terminal_task.capability_id) == capability_id
                and _text(terminal_task.input_artifact_id) == _text(task.input_artifact_id)
                and _text(terminal_task.goal_id) == _text(task.goal_id)
                and int(terminal_task.goal_revision or 0) == int(task.goal_revision or 0)
                and terminal_attempt is not None
                and _text(terminal_attempt.workflow_run_id) == job_id
                and _text(terminal_attempt.lease_owner) == _text(self.runner_id)
                and int(terminal_attempt.fencing_token or 0) == int(attempt.fencing_token or 0)
                and terminal_attempt.ended_at is None
                and terminal_attempt.cancel_requested_at is None
                and terminal_attempt.lease_expires_at is not None
                and _utc_datetime(terminal_attempt.lease_expires_at) > now
            )
            if communication_binding is not None:
                await verify_preparation_binding(receipt_db, communication_binding, source_run=terminal_root, allow_succeeded=True)
            terminal_authority_ok = (
                terminal_root is not None
                and terminal_root.status == "succeeded"
                and terminal_root.run_identity == job_id
                and (
                    (
                        terminal_root.root_run_identity == communication_binding.native.parent_job_id
                        and terminal_root.parent_job_id == communication_binding.native.invocation_id
                        and terminal_root.parent_run_identity == communication_binding.native.invocation_id
                        and int(terminal_root.parent_fencing_token or 0) == communication_binding.child_fence
                    )
                    if communication_binding is not None else (
                        terminal_root.root_run_identity == procedure_binding.parent_job_id
                        and terminal_root.parent_job_id == procedure_binding.parent_job_id
                        and terminal_root.parent_run_identity == procedure_binding.parent_job_id
                        and int(terminal_root.parent_fencing_token or 0) == procedure_binding.parent_fencing_token
                    )
                    if procedure_binding is not None
                    else (
                        terminal_root.root_run_identity == job_id
                        and terminal_root.parent_job_id is None
                        and terminal_root.parent_run_identity is None
                    )
                )
                and terminal_root.owner_principal_id == task.owner_principal_id
                and terminal_root.session_id == task.owner_session_id
                and terminal_root.operator_session_id == task.owner_session_id
                and terminal_root.goal_id == task.goal_id
                and int(terminal_root.goal_revision or 0) == int(task.goal_revision)
                and terminal_root.input_digest == input_digest
                and terminal_root.authority_digest == authority_digest
                and terminal_goal is not None
                and terminal_binding is not None
                and terminal_consent is not None
                and terminal_connection is not None
                and terminal_binding.state == "selected"
                and terminal_binding.connection_id == terminal_connection.connection_id
                and terminal_binding.connection_id == terminal_consent.connection_id
                and terminal_binding.consent_id == terminal_consent.consent_id
                and int(terminal_binding.connection_revision or 0) == int(terminal_connection.revision or 0)
                and int(terminal_binding.consent_revision or 0) == int(terminal_consent.revision or 0)
                and int(terminal_consent.connection_revision or 0) == int(terminal_connection.revision or 0)
                and terminal_calendar_matches
                and terminal_session_ok
                and terminal_board_ok
            )
            if persisted is None or not terminal_authority_ok:
                raise CalendarIntegrationError(
                    "calendar_reconciliation_required",
                    "The Calendar terminal receipt no longer matches current authority",
                    status_code=409,
                    recovery_action="reconcile_external_effect",
                )
            persisted.status = "succeeded"
            persisted.updated_at = now
            await receipt_db.flush()
        return {"job_id": job_id, "status": "succeeded", "artifact_refs": finished.get("artifacts", []), "readback": result.get("read_2"), "memory_status": "no_learning", "admission_only": False}


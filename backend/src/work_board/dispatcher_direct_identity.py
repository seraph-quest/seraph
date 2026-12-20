"""Direct job identity/digests, lineage guards, projection, and general-task controls."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import Any, Mapping, cast
import uuid

from sqlalchemy import and_, func, or_
from sqlmodel import col, select

from config.settings import settings
from src.approval.runtime import reset_runtime_context, set_runtime_context
from src.artifacts.registry import artifact_id_for
from src.auth.service import AuthFailure
from src.db.engine import get_session
from src.security.trust_contract import AuthorityGrant, PrincipalType, TrustPrincipal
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
from src.guardian.goal_snapshot_to_file import (
    CAPABILITY_ID as GOAL_SNAPSHOT_CAPABILITY,
    CAPABILITY_VERSION as GOAL_SNAPSHOT_VERSION,
    GoalSnapshotToFileRequest,
    GoalSnapshotToFileResult,
    normalize_workspace_relative_path,
)
from src.tools.work_board_tools import WorkBoardWorkerHost
from src.utils.clock import get_clock
from src.work_board.authored_packages import capability_spec, is_authored, is_tool_package
from src.work_board.communication_contracts import CommunicationPreparationBinding
from src.work_board.dispatcher_contracts import (
    DEFAULT_RUNTIME_SECONDS,
    DISPATCHER_PRINCIPAL,
    DISPATCHER_SERVICE,
    DISPATCHER_SESSION,
    MAX_RUNTIME_SECONDS,
    ProcedureChildBinding,
    REGISTERED_CAPABILITIES,
    TypedInputError,
    _SHA256,
    _WorkBoardDispatcherBase,
    _as_list,
    _as_mapping,
    _board_attempt_uuid,
    _dispatcher_cls,
    _github_approval_block_projection,
    _lease,
    _load_json_mapping,
    _mapping_field,
    _now,
    _resolve_approval_repository,
    _resolve_authenticate_session,
    _resolve_build_repo_repair_executor_compat,
    _resolve_goal_snapshot_service,
    _resolve_parse_typed_input,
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
)
from src.work_board.tools import WorkBoardWorkerRequest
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


class DispatcherDirectIdentityMixin(_WorkBoardDispatcherBase):
    """Direct job identity/authority computation, registered execution, and operator controls."""

    @staticmethod
    def _adapter_job_id(result: Mapping[str, Any]) -> str | None:
        for candidate in (
            result.get("job_id"),
            (result.get("job") or {}).get("job_id") if isinstance(result.get("job"), Mapping) else None,
            (result.get("job") or {}).get("run_identity") if isinstance(result.get("job"), Mapping) else None,
        ):
            value = _text(candidate)
            if value:
                return value
        return None

    @staticmethod
    def _direct_job_identity(
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        procedure_binding: ProcedureChildBinding | None = None,
    ) -> tuple[str, str, str, str | None, str]:
        """Return the reviewed root/binding identity for one direct adapter.

        The durable binding is the recovery authority.  These values are
        derived from the live task and typed input, never from a worker
        response, so a lookup cannot adopt a same-key run belonging to a
        different capability or owner.
        """

        capability_id = _text(task.capability_id)
        binding_key = f"{task.task_id}:{attempt.attempt_id}"
        if capability_id == "inference.near-text.v1":
            from src.work_board.near_text_native import job_id, CAPABILITY
            return job_id(task,attempt),task.owner_principal_id,CAPABILITY,None,binding_key
        if capability_id == "memory.opportunity-preference.v1":
            from src.work_board.opportunity_preference_native import job_id
            return job_id(task,attempt),task.owner_principal_id,capability_id,None,binding_key
        if capability_id == "work.document-compare.v1":
            from src.work_board.document_compare_native import job_id, JOB_KIND
            return job_id(task,attempt),task.owner_principal_id,JOB_KIND,None,binding_key
        if is_tool_package(capability_id):
            from src.work_board.tool_package_native import job_id, native_kind
            return job_id(task,attempt),task.owner_principal_id,native_kind(task),None,binding_key
        if capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
            from src.work_board.pipeline_cpu import job_id
            return job_id(task, attempt), task.owner_principal_id, capability_id, None, binding_key
        if capability_id == "guardian-routine.v2":
            from src.workflows.procedure_v2_runtime import procedure_v2_runtime

            parent_job_id, _invocation_uuid = procedure_v2_runtime._parent_identity(
                inputs,
                task.task_id,
                attempt.attempt_id,
            )
            return (
                parent_job_id,
                task.owner_principal_id,
                "guardian_routine_v2",
                None,
                binding_key,
            )
        if capability_id == "guardian.research-watch.v1":
            occurrence = _board_attempt_uuid(attempt.attempt_id, task.task_id).hex
            watch_id = _text(inputs.get("watch_id"))
            return (
                f"source-watch:{watch_id}:{occurrence}",
                "service:guardian-source-watch",
                "guardian_source_watch",
                "guardian-source-watch",
                binding_key,
            )
        if capability_id == "engineering.repo-change.v1":
            from src.api.workflows import _repo_change_job_id

            return (
                _repo_change_job_id(task.owner_principal_id, binding_key),
                task.owner_principal_id,
                "engineering.repo-change.v1",
                None,
                binding_key,
            )
        if capability_id == "engineering.repo-repair.v1":
            repair_job_id = "repo-repair-" + hashlib.sha256(
                (
                    "engineering.repo-repair.v1\0"
                    + task.owner_principal_id
                    + "\0"
                    + task.task_id
                    + "\0"
                    + attempt.attempt_id
                ).encode("utf-8")
            ).hexdigest()[:32]
            return (
                repair_job_id,
                task.owner_principal_id,
                "engineering.repo-repair.v1",
                None,
                binding_key,
            )
        if capability_id == "work.github-followthrough.v1":
            from src.extensions.github_followthrough import _operation_id

            attempt_uuid = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"seraph:work-board-attempt:{task.task_id}:{attempt.attempt_id}",
            )
            return (
                f"ghfollow_{_operation_id(task.owner_principal_id, attempt_uuid).hex}",
                task.owner_principal_id,
                "github_followthrough_v1",
                None,
                binding_key,
            )
        if capability_id == "guardian-routine.v1":
            routine_id = _text(inputs.get("routine_id"))
            attempt_uuid = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"seraph:work-board-attempt:{task.task_id}:{attempt.attempt_id}",
            )
            return (
                f"routine-invocation:{routine_id}:{str(attempt_uuid)}",
                task.owner_principal_id,
                "routine_invocation",
                None,
                binding_key,
            )
        if capability_id == "calendar.meeting-prep.v1":
            from src.integrations.google_calendar import calendar_job_id

            return (
                procedure_binding.child_job_id if procedure_binding is not None else None
                or calendar_job_id(task.owner_principal_id, task.task_id, attempt.attempt_id),
                task.owner_principal_id,
                "calendar_meeting_prep",
                None,
                binding_key,
            )
        if capability_id == "work.mail-reply-draft.v1":
            from src.workflows.mail_reply_draft import reply_job_id

            return (
                reply_job_id(task.owner_principal_id, task.task_id, attempt.attempt_id),
                task.owner_principal_id,
                "mail_reply_draft",
                None,
                binding_key,
            )
        if capability_id == "work.mail-reply-draft.v1":
            from src.workflows.mail_reply_draft import reply_job_id

            return (
                reply_job_id(task.owner_principal_id, task.task_id, attempt.attempt_id),
                task.owner_principal_id,
                "mail_reply_draft",
                None,
                binding_key,
            )
        raise TypedInputError("capability_unregistered", "the task names no registered capability")

    @staticmethod
    def _direct_input_digest(
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
    ) -> str:
        """Compute the service input digest where the adapter contract is closed."""

        capability_id = _text(task.capability_id)
        if capability_id == "inference.near-text.v1":
            from src.work_board.near_text_native import immutable_inputs
            return _safe_digest(immutable_inputs(task,inputs))
        if task.capability_id == "memory.opportunity-preference.v1":
            from src.work_board.opportunity_preference_native import spec_for
            return _safe_digest(spec_for(task,attempt,inputs,deadline=_now()).inputs)
        if capability_id == "work.document-compare.v1":
            from src.work_board.document_compare_native import immutable_inputs
            return _safe_digest(immutable_inputs(task,inputs))
        if is_tool_package(capability_id):
            from src.work_board.tool_package_native import immutable_inputs
            return _safe_digest(immutable_inputs(task,inputs))
        if capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
            from src.work_board.pipeline_cpu import spec_for
            return _safe_digest(spec_for(task, attempt, inputs, deadline=_now()).inputs)
        handoff_binding = _dispatcher_cls()._direct_handoff_binding(attempt)
        if capability_id == "guardian-routine.v2":
            return _safe_digest(
                {
                    "routine_id": _text(inputs.get("routine_id")),
                    "version": int(inputs.get("version") or 0),
                    "expected_routine_revision": int(inputs.get("expected_routine_revision") or 0),
                    "goal_id": _text(inputs.get("goal_id")),
                    "expected_goal_revision": int(inputs.get("expected_goal_revision") or 0),
                    "parameters": _as_mapping(inputs.get("parameters")),
                    "invocation_uuid": _text(inputs.get("invocation_uuid")),
                    **handoff_binding,
                }
            )
        if capability_id == "guardian.research-watch.v1":
            occurrence = _board_attempt_uuid(attempt.attempt_id, task.task_id).hex
            return _safe_digest({"watch_id": _text(inputs.get("watch_id")), "occurrence_id": occurrence, **handoff_binding})
        if capability_id == "engineering.repo-change.v1":
            return _safe_digest(
                {
                    "candidate_id": _text(inputs.get("candidate_id")),
                    "repository_path": _text(inputs.get("repository_path")),
                    "patch_artifact_id": _text(inputs.get("patch_artifact_id")),
                    "patch_sha256": _text(inputs.get("patch_sha256")).lower(),
                    "allowed_paths": list(inputs.get("allowed_paths") or []),
                    "test_args": list(inputs.get("test_args") or []),
                    "evidence_refs": list(inputs.get("evidence_refs") or []),
                    **handoff_binding,
                }
            )
        if capability_id == "engineering.repo-repair.v1":
            # The typed input artifact is the immutable producer contract.  A
            # digest of only the nested input would permit an envelope drift
            # between task creation and execution.
            digest = _text(getattr(task, "typed_input_digest", None)).lower()
            if not _SHA256.fullmatch(digest):
                raise TypedInputError("typed_input_digest_mismatch", "the repair task has no canonical input artifact digest")
            return digest
        if capability_id == "work.github-followthrough.v1":
            attempt_uuid = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"seraph:work-board-attempt:{task.task_id}:{attempt.attempt_id}",
            )
            return _safe_digest(
                {
                    "dossier_artifact_id": _text(inputs.get("dossier_artifact_id")),
                    "dossier_sha256": _text(inputs.get("dossier_sha256")).lower(),
                    "connection_revision": int(cast(Any, inputs.get("connection_revision"))),
                    "action": _text(inputs.get("action")),
                    "title": inputs.get("title"),
                    "body": _text(inputs.get("body")),
                    "issue_number": inputs.get("issue_number"),
                    "attempt_uuid": str(attempt_uuid),
                    **handoff_binding,
                }
            )
        if capability_id == "guardian-routine.v1":
            attempt_uuid = uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"seraph:work-board-attempt:{task.task_id}:{attempt.attempt_id}",
            )
            return _safe_digest(
                {
                    "routine_id": _text(inputs.get("routine_id")),
                    "routine_version": int(cast(Any, inputs.get("version"))),
                    "source_watch_id": _text(inputs.get("source_watch_id")),
                    "source_watch_revision": int(cast(Any, inputs.get("expected_watch_revision"))),
                    "invocation_uuid": str(attempt_uuid),
                    **handoff_binding,
                }
            )
        if capability_id == "calendar.meeting-prep.v1":
            from src.integrations.google_calendar import calendar_input_digest

            return calendar_input_digest(inputs, parent_handoff=handoff_binding)
        if capability_id == "work.mail-reply-draft.v1":
            from src.workflows.mail_reply_draft import canonical_digest, input_payload

            return canonical_digest({"input": input_payload(inputs), **handoff_binding})
        raise TypedInputError("capability_unregistered", "the task names no registered capability")

    @staticmethod
    def _direct_handoff_binding(attempt: WorkBoardAttempt) -> dict[str, Any]:
        context = _dispatcher_cls()._attempt_parent_handoffs(attempt)
        if not context:
            return {}
        return {
            "parent_handoff_context": context,
            "parent_handoff_digest": _text(getattr(attempt, "parent_handoff_digest", None)),
        }

    async def _lookup_direct_job_id(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
    ) -> str | None:
        lookup = getattr(self.jobs, "get_by_idempotency_binding", None)
        if lookup is None:
            # An unavailable lookup cannot prove that admission was refused.
            # Treating this as an absent binding would delete a pending claim
            # while the durable service may already own an effect.
            raise DurableJobError("admission_binding_lookup_unavailable")
        _response, existing, expected = await self._canonical_direct_admission(
            task,
            attempt,
            inputs,
            runtime_seconds=DEFAULT_RUNTIME_SECONDS,
        )
        if _text(existing.get("job_id") or existing.get("run_identity")) != _text(expected["job_id"]):
            raise DurableJobIdempotencyConflict("direct adapter binding returned a different root")
        return _text(existing.get("job_id") or existing.get("run_identity"))

    @staticmethod
    def _direct_expected_identity(
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        projection: Mapping[str, Any] | None = None,
        *,
        procedure_binding: ProcedureChildBinding | None = None,
    ) -> dict[str, Any]:
        if task.capability_id in {"work.document-compare.v1", "inference.near-text.v1"} or is_tool_package(task.capability_id):
            if not isinstance(projection, Mapping):
                raise DurableJobIdempotencyConflict("document expiry snapshot requires canonical admission")
            return _dispatcher_cls()._canonical_identity_from_projection(task, attempt, inputs, projection)
        expected_job_id, owner_principal_id, job_kind, service_id, binding_key = _dispatcher_cls()._direct_job_identity(
            task,
            attempt,
            inputs,
            procedure_binding=procedure_binding,
        )
        owner_kind = "service" if service_id else "user"
        capability_version = _dispatcher_cls()._direct_capability_version(task)
        # Never adopt a persisted digest as the expected value.  A durable
        # projection is evidence to compare against the live task/input
        # contract, not an authority to redefine that contract.
        input_digest = _dispatcher_cls()._direct_input_digest(task, attempt, inputs)
        authority_digest = _dispatcher_cls()._direct_authority_digest(task, attempt, inputs)
        run_fingerprint = _dispatcher_cls()._direct_run_fingerprint(task, attempt, inputs)
        return {
            "owner_principal_id": owner_principal_id,
            "owner_kind": owner_kind,
            "service_id": service_id,
            "job_id": expected_job_id,
            "job_kind": job_kind,
            "goal_id": task.goal_id,
            "goal_revision": task.goal_revision,
            "operator_session_id": task.owner_session_id,
            "session_id": task.owner_session_id,
            "capability_id": task.capability_id,
            "capability_version": capability_version,
            "idempotency_scope": "work-board-attempt",
            "idempotency_key": binding_key,
            "input_digest": input_digest,
            "authority_digest": authority_digest,
            "run_fingerprint": run_fingerprint,
        }

    @staticmethod
    def _direct_capability_version(task: WorkBoardTask) -> str:
        """Return the version used by the existing capability service."""

        capability = _text(task.capability_id)
        if is_tool_package(capability):
            return "1"
        return {
            "guardian.research-watch.v1": "1",
            "engineering.repo-change.v1": "engineering.repo-change.v1",
            "work.github-followthrough.v1": "1",
            "guardian-routine.v1": "guardian-routine.v1",
            "engineering.repo-repair.v1": "1",
            "guardian-routine.v2": "guardian-routine.v2",
            "calendar.meeting-prep.v1": "1",
            "work.mail-reply-draft.v1": "1",
        }.get(capability, REGISTERED_CAPABILITIES[capability].version)

    @staticmethod
    def _direct_authority_digest(
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
    ) -> str:
        if task.capability_id == "memory.opportunity-preference.v1":
            from src.work_board.opportunity_preference_native import spec_for
            return _safe_digest(spec_for(task,attempt,inputs,deadline=_now()).declared_authority)
        if task.capability_id == "work.document-compare.v1":
            raise DurableJobIdempotencyConflict("document expiry snapshot requires canonical admission")
        if is_tool_package(task.capability_id):
            from src.work_board.tool_package_native import authority_for
            return _safe_digest(authority_for(task,attempt,inputs))
        if task.capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
            from src.work_board.pipeline_cpu import spec_for
            return _safe_digest(spec_for(task, attempt, inputs, deadline=_now()).declared_authority)
        if _text(task.capability_id) == "calendar.meeting-prep.v1":
            from src.integrations.google_calendar import calendar_authority, digest

            authority = calendar_authority(task=task, attempt=attempt)
            if inputs.get("connected_sources"):
                authority["connected_sources_digest"] = digest(inputs["connected_sources"])
            return digest(authority)
        if _text(task.capability_id) == "engineering.repo-repair.v1":
            return _safe_digest(
                _dispatcher_cls()._repo_repair_authority_payload(
                    task,
                    attempt,
                    input_digest=_dispatcher_cls()._direct_input_digest(task, attempt, inputs),
                )
            )
        if _text(task.capability_id) == "work.mail-reply-draft.v1":
            from src.workflows.mail_reply_draft import authority_payload, canonical_digest

            return canonical_digest(authority_payload(task=task, inputs=inputs))
        return _safe_digest(
            {
                "owner_principal_id": task.owner_principal_id,
                "owner_session_id": task.owner_session_id,
                "goal_id": task.goal_id,
                "goal_revision": task.goal_revision,
                "capability_id": task.capability_id,
                "executor_id": task.executor_id,
                "priority": task.priority,
                "attempt_id": attempt.attempt_id,
                "finite_authority": True,
                "runtime_cap": MAX_RUNTIME_SECONDS,
            }
        )

    @staticmethod
    def _repo_repair_authority_payload(
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        *,
        input_digest: str,
        preflight: Any | None = None,
    ) -> dict[str, Any]:
        """Build the immutable repair authority used by admission and replay.

        The requested job deadline is persisted separately on the durable root.
        This payload carries the fixed capability ceiling so a replay cannot
        derive a different authority digest from a caller-selected timeout.
        """

        from src.workflows.repo_repair import _sandbox_authority_payload

        sandbox = _resolve_build_repo_repair_executor_compat()
        sandbox_selectors = _sandbox_authority_payload(sandbox, preflight)
        return {
            "principal": task.owner_principal_id,
            "owner_kind": "user",
            "session_id": task.owner_session_id,
            "operator_session_id": task.owner_session_id,
            "goal_owner_principal_id": task.owner_principal_id,
            "goal_owner_session_id": task.owner_session_id,
            "goal_id": task.goal_id,
            "goal_revision": int(task.goal_revision),
            "capability_id": task.capability_id,
            "capability_version": "1",
            "executor_id": registered_executor_id("engineering.repo-repair.v1"),
            "attempt_id": attempt.attempt_id,
            "task_id": task.task_id,
            "input_artifact_id": _text(task.input_artifact_id),
            "input_artifact_digest": input_digest,
            "finite_authority": True,
            "limits": {
                "runtime_seconds": MAX_RUNTIME_SECONDS,
                "max_attempts": 1,
            },
            "budget_microusd": 0,
            "required_permissions": list(sandbox_selectors.get("required_permissions") or []),
            **sandbox_selectors,
        }

    @staticmethod
    def _direct_run_fingerprint(
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
    ) -> str:
        if task.capability_id == "memory.opportunity-preference.v1":
            from src.work_board.opportunity_preference_native import spec_for
            return spec_for(task,attempt,inputs,deadline=_now()).run_fingerprint
        if task.capability_id == "work.document-compare.v1":
            raise DurableJobIdempotencyConflict("document expiry snapshot requires canonical admission")
        if is_tool_package(task.capability_id):
            from src.work_board.tool_package_native import spec_for
            return spec_for(task,attempt,inputs,deadline=_now()).run_fingerprint
        if task.capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
            from src.work_board.pipeline_cpu import spec_for
            return spec_for(task, attempt, inputs, deadline=_now()).run_fingerprint
        # Existing governed services use the canonical durable input digest as
        # their run fingerprint when they do not provide a separate one.
        return _dispatcher_cls()._direct_input_digest(task, attempt, inputs)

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
        """Validate and return the identity emitted by the governed adapter.

        Direct capabilities own their durable input and authority envelopes.
        The board therefore does not recreate a board-shaped digest.  It
        validates the service's admission projection against the immutable
        task/attempt identity and carries the already admitted digests into
        the fenced board link.
        """

        if communication_binding is not None:
            from src.work_board.communication_preparation import verify_source_projection
            verify_source_projection(communication_binding, task, attempt, projection)
        elif projection.get("declared_authority", {}).get("communication_preparation") is not None:
            raise DurableJobIdempotencyConflict("original communications preparation issuer is required")
        expected_job_id, expected_owner, expected_kind, expected_service, binding_key = (
            _dispatcher_cls()._direct_job_identity(task, attempt, inputs, procedure_binding=procedure_binding)
        )
        owner = _as_mapping(projection.get("owner"))
        authority = (
            _as_mapping(projection.get("declared_authority"))
        )
        actual_job_id = _text(projection.get("job_id") or projection.get("run_identity"))
        actual_owner = _text(owner.get("principal_id"))
        actual_owner_kind = _text(owner.get("kind"))
        actual_service = _text(owner.get("service_id")) or None
        actual_job_kind = _text(projection.get("job_kind"))
        actual_capability = _text(authority.get("capability_id")) or actual_job_kind
        actual_session = _text(projection.get("session_id"))
        actual_operator_session = _text(projection.get("operator_session_id")) or actual_session
        actual_scope = _text(
            projection.get("idempotency_scope")
            or (projection.get("idempotency") or {}).get("scope")
        )
        actual_key = _text(
            projection.get("idempotency_key")
            or (projection.get("idempotency") or {}).get("key")
        )
        actual_binding = _text(
            projection.get("idempotency_binding")
            or (projection.get("idempotency") or {}).get("binding")
        )
        expected_version = _dispatcher_cls()._direct_capability_version(task)
        actual_version = _text(projection.get("capability_version"))
        mismatched = (
            actual_job_id != expected_job_id
            or actual_owner != expected_owner
            or actual_owner_kind != ("service" if expected_service else "user")
            or actual_service != expected_service
            or actual_job_kind != expected_kind
            or actual_capability != _text(task.capability_id)
            or _text(projection.get("goal_id")) != _text(task.goal_id)
            or int(projection.get("goal_revision") or 0) != int(task.goal_revision)
            or actual_session != _text(task.owner_session_id)
            or actual_operator_session != _text(task.owner_session_id)
            or actual_version != expected_version
            or actual_scope != "work-board-attempt"
            or actual_key != binding_key
        )
        if mismatched:
            raise DurableJobIdempotencyConflict(
                "adapter admission projection conflicts with the board attempt identity"
            )

        digests = {
            "input_digest": _text(projection.get("input_digest")),
            "authority_digest": _text(projection.get("authority_digest")),
            "run_fingerprint": _text(projection.get("run_fingerprint")),
        }
        if any(len(value) != 64 or any(char not in "0123456789abcdefABCDEF" for char in value) for value in digests.values()):
            raise DurableJobIdempotencyConflict(
                "adapter admission projection is missing canonical immutable digests"
            )
        if task.capability_id == "inference.near-text.v1":
            from src.work_board.near_text_native import immutable_inputs, digest
            expected_input = _safe_digest(immutable_inputs(task,inputs))
            if (digests["input_digest"] != expected_input or digests["authority_digest"] != _safe_digest(authority)
                or digests["run_fingerprint"] != digest([immutable_inputs(task,inputs),authority])
                or authority.get("input_digest") != task.typed_input_digest
                or authority.get("task_id") != task.task_id or authority.get("attempt_id") != attempt.attempt_id
                or authority.get("runtime_path") != "near_text_native"):
                raise DurableJobIdempotencyConflict("NEAR original immutable admission changed")
        elif task.capability_id == "work.document-compare.v1":
            from src.work_board.document_compare_native import spec_for
            original_deadline = _utc_datetime(datetime.fromisoformat(str(projection.get("deadline_at"))))
            expected_spec = spec_for(task, attempt, inputs, deadline=original_deadline,
                expiries=authority.get("execution_expiries"))
            expected_digests = {"input_digest": _dispatcher_cls()._direct_input_digest(task, attempt, inputs),
                "authority_digest": _safe_digest(expected_spec.declared_authority),
                "run_fingerprint": expected_spec.run_fingerprint}
            if expected_spec.deadline_at != original_deadline or digests != expected_digests:
                raise DurableJobIdempotencyConflict("document original execution window or admission digest changed")
        elif is_tool_package(task.capability_id):
            from src.work_board.tool_package_native import spec_for as tool_package_spec_for
            original_deadline=_utc_datetime(datetime.fromisoformat(str(projection.get("deadline_at"))))
            if is_authored(task.capability_id):
                from src.work_board.authored_packages import load_registration,registration_scope
                released=any(item.get("checkpoint_id")=="tool-package:process" and item.get("payload",{}).get("admission_status")=="admitted"
                    for item in projection.get("checkpoints",[]))
                registration=load_registration(task.capability_id,original_pin=authority.get("pack"),continuation=released)
                with registration_scope(registration):
                    expected_spec=tool_package_spec_for(task,attempt,inputs,deadline=original_deadline,
                        expiry_facts=authority.get("execution_expiries"))
            else:
                expected_spec=tool_package_spec_for(task,attempt,inputs,deadline=original_deadline,
                    expiry_facts=authority.get("execution_expiries"))
            if (expected_spec.deadline_at!=original_deadline or digests!={
                "input_digest":_dispatcher_cls()._direct_input_digest(task,attempt,inputs),
                "authority_digest":_safe_digest(expected_spec.declared_authority),"run_fingerprint":expected_spec.run_fingerprint}):
                raise DurableJobIdempotencyConflict("tool package original execution window or admission digest changed")
        elif task.capability_id in {"work.evidence-dossier.v1", "work.local-evidence-report.v1"}:
            expected_digests = {
                "input_digest": _dispatcher_cls()._direct_input_digest(task, attempt, inputs),
                "authority_digest": _dispatcher_cls()._direct_authority_digest(task, attempt, inputs),
                "run_fingerprint": _dispatcher_cls()._direct_run_fingerprint(task, attempt, inputs),
            }
            if digests != expected_digests:
                raise DurableJobIdempotencyConflict("CPU evidence immutable admission digest changed")
        if _text(task.capability_id) == "engineering.repo-repair.v1":
            expected_authority = _dispatcher_cls()._repo_repair_authority_payload(
                task,
                attempt,
                input_digest=_dispatcher_cls()._direct_input_digest(task, attempt, inputs),
            )
            # Posture hashes are captured from the durable projection during
            # admission.  Reconstructing a preflight here would block this
            # synchronous identity helper and could select a different
            # descriptor; server-owned projection fields are the exact
            # immutable selectors already checked below.
            for selector in (
                "sandbox_profile",
                "sandbox_image_digest",
                "sandbox_limits_digest",
                "sandbox_socket_digest",
                "executor_kind",
                "executor_profile",
                "executor_posture",
                "executor_posture_digest",
                "required_permissions",
                "local_host_execution_required",
            ):
                if selector in authority:
                    expected_authority[selector] = authority[selector]
            # Approval binding is a deliberate post-admission authority
            # extension.  Recovery must validate the persisted approval id as
            # part of that same authority digest rather than comparing the
            # queued projection with the pre-approval admission envelope.
            projected_approval_id = _text(authority.get("approval_id"))
            if projected_approval_id:
                expected_authority["approval_id"] = projected_approval_id
            expected_digests = {
                "input_digest": _dispatcher_cls()._direct_input_digest(task, attempt, inputs),
                "authority_digest": _safe_digest(expected_authority),
                "run_fingerprint": _dispatcher_cls()._direct_run_fingerprint(task, attempt, inputs),
            }
            if digests != expected_digests:
                raise DurableJobIdempotencyConflict(
                    "repository repair admission projection changed the task-bound digest contract"
                )
        identity = {
            "owner_principal_id": expected_owner,
            "owner_kind": "service" if expected_service else "user",
            "service_id": expected_service,
            "job_id": expected_job_id,
            "job_kind": expected_kind,
            "goal_id": task.goal_id,
            "goal_revision": task.goal_revision,
            "operator_session_id": task.owner_session_id,
            "session_id": task.owner_session_id,
            "capability_id": task.capability_id,
            "capability_version": expected_version,
            "idempotency_scope": "work-board-attempt",
            "idempotency_key": binding_key,
            "input_digest": digests["input_digest"],
            "authority_digest": digests["authority_digest"],
            "run_fingerprint": digests["run_fingerprint"],
        }
        if actual_binding:
            identity["idempotency_binding"] = actual_binding
        return identity

    async def _canonical_direct_admission(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        inputs: Mapping[str, Any],
        *,
        runtime_seconds: int,
    ) -> tuple[Mapping[str, Any], Mapping[str, Any], dict[str, Any]]:
        """Re-enter one adapter's effect-free admission path and verify it.

        This is the restart/recovery seam.  Each existing service rebuilds its
        own canonical DurableJobSpec and applies the common binding through its
        normal admission repository.  The board only links the durable
        projection returned by that service; it never invents service digests.
        """

        lookup = getattr(self.jobs, "get_by_idempotency_binding", None)
        if lookup is None:
            raise DurableJobError("admission_binding_lookup_unavailable")
        procedure_binding: ProcedureChildBinding | None = None
        if _text(task.capability_id) == "calendar.meeting-prep.v1" and _text(attempt.workflow_run_id):
            # Recovery may re-enter this effect-free adapter after a process
            # restart.  Rebuild the same server-owned typed binding from the
            # persisted parent/root/board rows; never let persisted scalar
            # strings select a different Calendar root.
            existing_job_id = _text(attempt.workflow_run_id)
            existing_root = await self.jobs.get_job(existing_job_id)
            existing_authority = (
                _mapping_field(existing_root, "declared_authority")
            )
            parent_job_id = _text(existing_authority.get("routine_parent_job_id"))
            if parent_job_id:
                parent = await self.jobs.get_job(parent_job_id)
                step_id = _text(existing_authority.get("routine_step_id"))
                parent_authority = (
                    _mapping_field(parent, "declared_authority")
                )
                if not isinstance(parent, Mapping) or not step_id:
                    raise DurableJobError("procedure_parent_authority_stale")
                procedure_binding = self._build_procedure_child_binding(
                    parent=parent,
                    step={
                        "step_id": step_id,
                        "capability_id": task.capability_id,
                        "capability_version": "1",
                    },
                    descriptor={
                        "plan_digest": _text(parent_authority.get("plan_digest")),
                        "plan": {"template_id": _text(parent_authority.get("template_id"))},
                        "routine_version": int(parent_authority.get("routine_version") or 0),
                    },
                    child_id=existing_job_id,
                    child_task=task,
                    child_attempt=attempt,
                    input_payload=inputs,
                )
                await self._validate_procedure_child_binding(procedure_binding, projection=existing_root)
        adapter_kwargs: dict[str, Any] = {
            "runtime_seconds": runtime_seconds,
            "admission_only": True,
        }
        # The procedure binding is a server-built native-child authority.  Do
        # not pass a None compatibility keyword to ordinary direct adapters;
        # only a validated native binding may reach the adapter seam.
        if procedure_binding is not None:
            adapter_kwargs["procedure_binding"] = procedure_binding
        response = await self._execute_direct_adapter(
            task,
            attempt,
            inputs,
            **adapter_kwargs,
        )
        job_id = self._adapter_job_id(response)
        if not job_id:
            raise DurableJobError("admission_binding_missing")
        projection = await self.jobs.get_job(job_id)
        if not isinstance(projection, Mapping):
            candidate = response.get("job") if isinstance(response, Mapping) else None
            projection = candidate if isinstance(candidate, Mapping) else None
        if not isinstance(projection, Mapping):
            raise DurableJobError("durable_run_projection_missing")
        expected = self._canonical_identity_from_projection(
            task,
            attempt,
            inputs,
            projection,
            procedure_binding=procedure_binding,
        )
        found = await lookup(
            owner_principal_id=expected["owner_principal_id"],
            goal_id=expected["goal_id"],
            goal_revision=expected["goal_revision"],
            idempotency_scope=expected["idempotency_scope"],
            idempotency_key=expected["idempotency_key"],
            expected_job_id=expected["job_id"],
            owner_kind=expected["owner_kind"],
            service_id=expected["service_id"],
            session_id=expected["session_id"],
            operator_session_id=expected["operator_session_id"],
            job_kind=expected["job_kind"],
            capability_version=expected["capability_version"],
            input_digest=expected["input_digest"],
            authority_digest=expected["authority_digest"],
            run_fingerprint=expected["run_fingerprint"],
        )
        if not isinstance(found, Mapping):
            raise DurableJobError("admission_binding_missing")
        if _text(found.get("job_id") or found.get("run_identity")) != expected["job_id"]:
            raise DurableJobIdempotencyConflict("durable admission returned a different root")
        return response, found, expected

    async def _close_unadmitted_or_block(
        self,
        claim: BoardDispatchClaim,
        reason: str,
        *,
        retryable_input: bool = False,
    ) -> None:
        try:
            async with self.session_provider() as db:
                await self.repository.close_proved_absent_attempt(
                    db,
                    claim.task.task_id,
                    claim.attempt.attempt_id,
                    expected_revision=claim.task.task_revision,
                    board_fence=claim.attempt.fencing_token,
                    lease_owner=claim.attempt.lease_owner or self.runner_id,
                    absence_proven=True,
                    block_kind="capability" if retryable_input else "reconcile_admission_binding",
                    block_reason=reason,
                    actor_principal_id=self.runner_id,
                    actor_session_id=self.runner_session,
                    now=self.now(),
                )
        except Exception:
            await self._project_blocked(
                claim,
                "capability" if retryable_input else reason,
                reason,
            )

    async def _refresh_claim(self, claim: BoardDispatchClaim) -> BoardDispatchClaim:
        """Reload task/attempt CAS state before projecting a post-link error."""

        owner = WorkBoardOwner(
            principal_id=claim.task.owner_principal_id,
            session_id=claim.task.owner_session_id,
        )
        async with self.session_provider() as db:
            detail = await self.repository.get_detail(db, owner, claim.task.task_id)
        current_attempt = next(
            (
                item
                for item in detail.get("attempts", [])
                if item.attempt_id == claim.attempt.attempt_id
            ),
            None,
        )
        if current_attempt is None:
            raise BoardError("attempt_not_found", "The board attempt disappeared during recovery", status_code=409)
        return BoardDispatchClaim(detail["task"], current_attempt, claim.event)

    @classmethod
    def _direct_readback(
        cls,
        result: Mapping[str, Any],
        projection: Mapping[str, Any],
        job_id: str,
        *,
        communication_binding=None,
    ) -> dict[str, Any] | None:
        """Return only the canonical typed readback for a direct adapter.

        A direct adapter's ``verified`` flag and result digest describe its
        execution response.  They are not independent evidence.  The
        canonical durable root must be succeeded and must contain a run-bound
        readback receipt with a digest, readback identity, and verifier time.
        Reuse the same strict receipt parser used by the board wrapper so a
        direct capability cannot reach Done from a generic summary.
        """

        authority = _as_mapping(projection.get("declared_authority"))
        procedure_parent_id = _text(authority.get("routine_parent_job_id"))
        if communication_binding is not None:
            from src.work_board.communication_preparation import binding_authority
            from src.work_board.communication_contracts import CommunicationPreparationBinding
            lineage_ok = bool(type(communication_binding) is CommunicationPreparationBinding
                and authority.get("communication_preparation") == binding_authority(communication_binding)
                and _text(projection.get("parent_job_id")) == communication_binding.native.invocation_id
                and _text(projection.get("root_run_identity")) == communication_binding.native.parent_job_id
                and projection.get("parent_fencing_token") == communication_binding.child_fence
                and job_id == communication_binding.source_job_id)
        elif authority.get("communication_preparation") is not None:
            lineage_ok = False
        elif procedure_parent_id:
            try:
                procedure_parent_fence = int(authority.get("routine_parent_fencing_token") or 0)
                projected_parent_fence = int(projection.get("parent_fencing_token") or 0)
            except (TypeError, ValueError):
                return None
            expected_step_id = {
                "browser.public-task.v1": "public_browser_check",
                "calendar.meeting-prep.v1": "selected_meeting_prep",
            }.get(_text(authority.get("capability_id")))
            lineage_ok = bool(
                _text(projection.get("root_run_identity")) == procedure_parent_id
                and _text(projection.get("parent_run_identity")) == procedure_parent_id
                and _text(projection.get("parent_job_id")) == procedure_parent_id
                and projected_parent_fence == procedure_parent_fence
                and procedure_parent_fence > 0
                and expected_step_id is not None
                and _text(authority.get("routine_step_id")) == expected_step_id
            )
        else:
            lineage_ok = bool(
                _text(projection.get("root_run_identity")) == _text(job_id)
                and not _text(projection.get("parent_run_identity"))
                and not _text(projection.get("parent_job_id"))
            )
        observation_completed = (
            _text(authority.get("capability_id")) == "guardian.research-watch.v1"
            and _status(result) in {"baseline_initialized", "rebaseline_required", "no_change"}
        )
        if (
            _status(projection) != "succeeded"
            or (_status(result) not in {"succeeded", "completed"} and not observation_completed)
            or not lineage_ok
        ):
            return None
        return cls._workflow_readback(projection, job_id)

    @classmethod
    def _direct_verified(cls, result: Mapping[str, Any], projection: Mapping[str, Any], job_id: str) -> bool:
        """Compatibility predicate for focused adapter tests and callers."""

        return cls._direct_readback(result, projection, job_id) is not None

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
        """Check the exact durable root bound to the current board attempt."""

        owner = _as_mapping(projection.get("owner"))
        lease = _as_mapping(projection.get("lease"))
        idempotency = _as_mapping(projection.get("idempotency"))
        expected_idempotency_key = f"{task.task_id}:{attempt.attempt_id}"
        try:
            actual_goal_revision = int(projection.get("goal_revision") or 0)
            expected_goal_revision = int(task.goal_revision)
            actual_fence = int(lease.get("fencing_token") or 0)
            expected_fence = int(fencing_token)
        except (TypeError, ValueError, OverflowError):
            return False
        return bool(
            _text(projection.get("job_id") or projection.get("run_identity")) == job_id
            and _text(projection.get("run_identity")) == job_id
            and _text(projection.get("root_run_identity")) == job_id
            and not _text(projection.get("parent_run_identity"))
            and not _text(projection.get("parent_job_id"))
            and _text(projection.get("status")) == "running"
            and _text(owner.get("kind")) == "service"
            and _text(owner.get("principal_id")) == DISPATCHER_PRINCIPAL
            and _text(owner.get("service_id")) == DISPATCHER_SERVICE
            and _text(projection.get("job_kind")) == _text(task.capability_id)
            and _text(projection.get("capability_version")) == _text(
                REGISTERED_CAPABILITIES[_text(task.capability_id)].version
            )
            and _text(projection.get("session_id")) == _text(task.owner_session_id)
            and (
                not _text(projection.get("operator_session_id"))
                or _text(projection.get("operator_session_id")) == _text(task.owner_session_id)
            )
            and _text(projection.get("goal_id")) == _text(task.goal_id)
            and actual_goal_revision == expected_goal_revision
            and _text(idempotency.get("scope")) == "work-board-attempt"
            and _text(idempotency.get("key")) == expected_idempotency_key
            and _text(attempt.workflow_run_id) == job_id
            and _text(lease.get("owner")) == _text(lease_owner)
            and actual_fence == expected_fence
            and actual_fence > 0
        )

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
        """Check a GoalSnapshot child against one current board root/attempt."""

        owner = _as_mapping(projection.get("owner"))
        authority = _as_mapping(projection.get("declared_authority"))
        expected_child_id = f"goal-snapshot-work-board:{task.task_id}:{attempt.attempt_id}"
        try:
            actual_goal_revision = int(projection.get("goal_revision") or 0)
            expected_goal_revision = int(task.goal_revision)
            actual_parent_fence = int(projection.get("parent_fencing_token") or 0)
            expected_parent_fence = int(parent_fencing_token)
            authority_goal_revision = int(authority.get("goal_revision") or 0)
        except (TypeError, ValueError, OverflowError):
            return False
        return bool(
            child_job_id == expected_child_id
            and _text(projection.get("job_id") or projection.get("run_identity")) == expected_child_id
            and _text(projection.get("run_identity")) == expected_child_id
            and _text(projection.get("parent_run_identity")) == parent_job_id
            and _text(projection.get("parent_job_id")) == parent_job_id
            and _text(projection.get("root_run_identity")) == parent_job_id
            and actual_parent_fence == expected_parent_fence
            and _text(projection.get("job_kind")) == GOAL_SNAPSHOT_CAPABILITY
            and _text(projection.get("capability_version")) == GOAL_SNAPSHOT_VERSION
            and _text(projection.get("status")) == "succeeded"
            and _text(owner.get("kind")) == "service"
            and _text(owner.get("principal_id")) == "service:goal-snapshot"
            and _text(owner.get("service_id")) == "service:goal-snapshot"
            and _text(projection.get("session_id")) == _text(task.owner_session_id)
            and (
                not _text(projection.get("operator_session_id"))
                or _text(projection.get("operator_session_id")) == _text(task.owner_session_id)
            )
            and _text(projection.get("goal_id")) == _text(task.goal_id)
            and actual_goal_revision == expected_goal_revision
            and _text(authority.get("capability_id")) == GOAL_SNAPSHOT_CAPABILITY
            and _text(authority.get("capability_version")) == GOAL_SNAPSHOT_VERSION
            and _text(authority.get("principal")) == "service:goal-snapshot"
            and _text(authority.get("owner_kind")) == "service"
            and _text(authority.get("owner_principal_id")) == "service:goal-snapshot"
            and _text(authority.get("service_id")) == "service:goal-snapshot"
            and _text(authority.get("session_id")) == _text(task.owner_session_id)
            and _text(authority.get("goal_id")) == _text(task.goal_id)
            and authority_goal_revision == expected_goal_revision
            and _text(authority.get("goal_owner_principal_id")) == _text(task.owner_principal_id)
            and _text(authority.get("goal_owner_session_id")) == _text(task.owner_session_id)
            and _text(attempt.workflow_run_id) == parent_job_id
        )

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
        capability_id = _text(task.capability_id)
        if capability_id == "agent.task.v1":
            from src.work_board.contracts import GeneralTaskEnvelope
            if self.general_tasks is None:
                return {"verified": False, "reason": "general_task_inactive"}
            operator = await _resolve_authenticate_session(task.owner_session_id, touch=False)
            if operator.principal.principal_id != task.owner_principal_id:
                raise DurableJobError("general_task_owner_changed")
            envelope = GeneralTaskEnvelope.model_validate(dict(inputs))
            return await self.general_tasks.execute(self.jobs, job_id=job_id,
                owner=parent_runtime_owner, fence=parent_fence, envelope=envelope,
                principal=operator.principal, **({"resume_child": resume_child} if resume_child is not None else {}))
        if capability_id != GOAL_SNAPSHOT_CAPABILITY:
            return {
                "verified": False,
                "reason": REGISTERED_CAPABILITIES[capability_id].blocked_reason or "adapter_blocked",
                "result_refs": [{"reason_code": REGISTERED_CAPABILITIES[capability_id].blocked_reason or "adapter_blocked"}],
            }
        file_path = _text(inputs.get("file_path")) or f"work-board/{task.task_id}.md"
        principal = TrustPrincipal(
            principal_id="service:goal-snapshot",
            principal_type=PrincipalType.SERVICE,
            authenticated=True,
            grants=(AuthorityGrant.CAPABILITY_EXECUTE,),
            session_id=task.owner_session_id,
            # The board wrapper owns the parent lease.  The governed
            # GoalSnapshot adapter binds this service principal to its exact
            # deterministic child job when the nested durable run is
            # admitted.  Binding the wrapper id here would make the workflow
            # step reject its own child as an authenticated identity mismatch.
            job_id=cast(Any, None),
        )
        request = GoalSnapshotToFileRequest(
            goal_id=task.goal_id,
            goal_revision=task.goal_revision,
            file_path=file_path,
            owner_principal_id="service:goal-snapshot",
            service_id="service:goal-snapshot",
            session_id=task.owner_session_id,
            goal_owner_principal_id=task.owner_principal_id,
            goal_owner_session_id=task.owner_session_id,
            parent_job_id=job_id,
            parent_fencing_token=parent_fence,
            max_attempts=1,
            deadline_at=self.now() + timedelta(seconds=runtime_seconds),
            expected_outcome=task.title,
            reason="operator_work_board_task",
        )
        tokens = set_runtime_context(
            task.owner_session_id,
            "high_risk",
            trust_principal=principal,
        )
        worker_request = WorkBoardWorkerRequest(
            task_id=task.task_id,
            attempt_id=attempt.attempt_id,
            expected_task_revision=task.task_revision,
            board_fencing_token=attempt.fencing_token,
            workflow_run_id=job_id,
            workflow_fencing_token=parent_fence,
        )
        current_worker = asyncio.current_task()
        if current_worker is not None:
            self._active_worker_tasks[(task.task_id, attempt.attempt_id)] = current_worker
        try:
            with WorkBoardWorkerHost(worker_request):
                child = await _resolve_goal_snapshot_service()(
                    jobs=self.jobs,
                    authority_principal=principal,
                ).run(
                    request,
                    work_board_task_id=task.task_id,
                    work_board_attempt_id=attempt.attempt_id,
                    work_board_parent_handoff_context=self._attempt_parent_handoffs(attempt),
                    work_board_parent_handoff_digest=getattr(attempt, "parent_handoff_digest", None),
                )
        finally:
            if current_worker is not None:
                self._active_worker_tasks.pop((task.task_id, attempt.attempt_id), None)
            reset_runtime_context(tokens)
        if not isinstance(child, GoalSnapshotToFileResult):
            return {"verified": False, "reason": "adapter_result_invalid"}
        # The adapter result is a capability summary.  Board completion must
        # consume the child durable run's typed readback receipt, preserving
        # verifier identity and timestamp from canonical runtime evidence.
        root_projection = await self.jobs.get_job(job_id)
        root_lineage_matches = (
            isinstance(root_projection, Mapping)
            and self._board_root_lineage_matches(
                task,
                attempt,
                root_projection,
                job_id=job_id,
                lease_owner=parent_runtime_owner,
                fencing_token=parent_fence,
            )
        )
        child_job_id = child.job_id
        child_projection = await self.jobs.get_job(child_job_id)
        child_lineage_matches = (
            root_lineage_matches
            and isinstance(child_job_id, str)
            and isinstance(child_projection, Mapping)
            and self._goal_snapshot_child_lineage_matches(
                task,
                attempt,
                child_projection,
                child_job_id=child_job_id,
                parent_job_id=job_id,
                parent_fencing_token=parent_fence,
            )
        )
        child_proof = (
            self._workflow_readback(child_projection, child_job_id)
            if child_lineage_matches and isinstance(child_job_id, str) and isinstance(child_projection, Mapping)
            else None
        )
        verified = (
            child_lineage_matches
            and
            child.execution_status == "succeeded"
            and child.verification == "passed"
            and bool(child.content_sha256)
            and child.output_exists
            and child.workspace_contained
            and child.goal_id_read_back
            and child_proof is not None
            and child_proof.get("content_sha256") == child.content_sha256
        )
        unknown_effect = bool(child.reconciliation_required)
        reason = (
            "child_lineage_mismatch"
            if not child_lineage_matches
            else _stable_reason_code(child.reason or child.execution_status)
        )
        if not verified and not unknown_effect and child.execution_status == "succeeded":
            reason = "verified_readback_missing"
        refs = [
            {
                "job_id": child.job_id,
                "workflow_run_id": job_id,
                "status": child.durable_status,
                "content_sha256": child.content_sha256,
                "artifact_id": child.artifact_ref,
                "file_path": child.file_path,
                "verified": verified,
                "reason_code": reason,
                "learning": child.learning,
            }
        ]
        result = {
            "verified": verified,
            "unknown_effect": unknown_effect,
            "reason": reason,
            "content_sha256": child.content_sha256,
            "result_refs": refs,
            "artifact_refs": [
                {
                    "artifact_id": child.artifact_ref,
                    "file_path": child.file_path,
                    "content_sha256": child.content_sha256,
                    "exists": child.output_exists,
                }
            ],
            "child_job_id": child.job_id,
            "learning": child.learning,
        }
        if child_proof is not None:
            result.update(
                {
                    "receipt_kind": "readback",
                    "readback_id": child_proof.get("readback_id"),
                    "verified_at": child_proof.get("verified_at"),
                    "readback_workflow_run_id": child_proof.get("workflow_run_id"),
                }
            )
        return result

    async def _refresh_general_task_dispatch(self, task, attempt, job_id):
        """Read the current paired native phase, preserving the original attempt."""
        from src.work_board.channel_capture import staged_captured_source_identity
        with staged_captured_source_identity():
            from src.workflows.general_task_guard import _current_original_sql, _assert_joint_manifest, read_manifest
            from src.work_board.repository import _begin_sqlite_immediate
            async with self.session_provider() as db:
                await _begin_sqlite_immediate(db)
                parent = await self.jobs._fetch(db, job_id)
                if read_manifest(parent) is None:
                    return task, attempt, parent.lease_owner, parent.fencing_token
                parent, current_task, current_attempt, manifest = await _current_original_sql(self.jobs, db, job_id)
                _assert_joint_manifest(parent, current_task, current_attempt, manifest)
                if (current_task.task_id != task.task_id or current_attempt.attempt_id != attempt.attempt_id
                    or current_task.owner_principal_id != task.owner_principal_id
                    or current_task.owner_session_id != task.owner_session_id
                    or current_task.typed_input_digest != task.typed_input_digest
                    or current_task.goal_id != task.goal_id or current_task.goal_revision != task.goal_revision):
                    raise DurableJobError("general_task_original_dispatch_binding_changed")
                return current_task, current_attempt, parent.lease_owner, parent.fencing_token

    async def _settle_parent(
        self,
        job_id: str,
        owner: str,
        fence: int,
        outcome: Mapping[str, Any],
    ) -> None:
        current = await self.jobs.get_job(job_id)
        if not isinstance(current, Mapping) or _status(current) != "running":
            return
        learning = outcome.get("learning")
        learning_detail = {"learning": learning} if learning == "no_learning" else {}
        if outcome.get("verified"):
            target_path = _text((outcome.get("result_refs") or [{}])[0].get("file_path"))
            digest = _text(outcome.get("content_sha256"))
            readback = await self.jobs.record_effect(
                job_id,
                effect_type="board_child_readback",
                receipt_kind="readback",
                status="succeeded",
                target_path=target_path,
                target_digest=digest,
                content_sha256=digest,
                readback_id=_text(outcome.get("readback_id")),
                verified_at=_text(outcome.get("verified_at")),
                details={
                    "verified": True,
                    "output_exists": True,
                    "workspace_contained": True,
                    "goal_id_read_back": True,
                    "child_job_id": outcome.get("child_job_id"),
                    "artifact_id": _text((outcome.get("result_refs") or [{}])[0].get("artifact_id")),
                    **learning_detail,
                },
                owner=owner,
                fencing_token=fence,
                expected_revision=current.get("revision"),
            )
            await self.jobs.transition_job(
                job_id,
                "succeeded",
                owner=owner,
                fencing_token=fence,
                expected_revision=readback.get("revision"),
                result={
                    "child_job_id": outcome.get("child_job_id"),
                    "content_sha256": digest,
                    **learning_detail,
                },
                result_summary="board capability completed with independent readback",
            )
            return
        effect_status = "unknown" if outcome.get("unknown_effect") else "blocked"
        recorded = await self.jobs.record_effect(
            job_id,
            effect_type="board_child_execution",
            status=effect_status,
            details={
                "reason_code": _stable_reason_code(outcome.get("reason")),
                "child_job_id": outcome.get("child_job_id"),
                **learning_detail,
            },
            owner=owner,
            fencing_token=fence,
            expected_revision=current.get("revision"),
        )
        await self.jobs.transition_job(
            job_id,
            "blocked",
            owner=owner,
            fencing_token=fence,
            expected_revision=recorded.get("revision"),
            reason=_text(outcome.get("reason"))[:256] or "board_child_blocked",
            result=learning_detail or None,
            result_summary="board capability requires operator recovery",
        )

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
        from src.work_board.channel_capture import staged_captured_source_identity
        with staged_captured_source_identity():
            async with self.session_provider() as db:
                if task.capability_id == "agent.task.v1" and attempt.workflow_run_id:
                    from src.workflows.general_task_guard import _current, _current_original_sql, _assert_joint_manifest, read_manifest
                    parent = await self.jobs._fetch(db, attempt.workflow_run_id)
                    if read_manifest(parent) is not None:
                        if status in {WorkBoardStatus.review, WorkBoardStatus.done}:
                            from src.workflows.general_task_guard import stage_positive_parent
                            await stage_positive_parent(self.jobs, db, attempt.workflow_run_id)
                            parent, current_task, current_attempt, manifest, _envelope = await _current(self.jobs, db, attempt.workflow_run_id)
                        else:
                            parent, current_task, current_attempt, manifest = await _current_original_sql(self.jobs, db, attempt.workflow_run_id)
                        _assert_joint_manifest(parent, current_task, current_attempt, manifest)
                        if (current_task.task_id != task.task_id or current_attempt.attempt_id != attempt.attempt_id
                            or current_task.task_revision != board_revision
                            or current_attempt.fencing_token != attempt.fencing_token):
                            raise DurableJobError("general_task_current_projection_binding_changed")
                projected = await self.repository.project_attempt(
                    db,
                    task.task_id,
                    attempt.attempt_id,
                    expected_revision=board_revision,
                    board_fence=attempt.fencing_token,
                    lease_owner=lease_owner or self.runner_id,
                    status=status,
                    outcome=outcome,
                    verified_readback=dict(proof) if proof is not None else None,
                    communication_binding=communication_binding,
                    reconciled_github_root=reconciled_github_root,
                    block_kind=block_kind,
                    block_reason=block_reason,
                    result_refs=result_refs,
                    artifact_refs=artifact_refs,
                    receipt_refs=result_refs,
                    actor_principal_id=self.runner_id,
                    actor_session_id=self.runner_session,
                )
            try:
                if (projected.task.capability_id == "agent.task.v1"
                    and projected.attempt.ended_at is not None and projected.attempt.outcome == "verified"
                    and projected.task.status in {WorkBoardStatus.review, WorkBoardStatus.done}):
                    from src.work_board.channel_capture import maybe_publish_channel_output
                    await maybe_publish_channel_output(projected.task, projected.attempt.attempt_id)
            except Exception as exc:
                logger.info("channel output unavailable for %s: %s", projected.task.task_id, type(exc).__name__)
            if projected.task.status is WorkBoardStatus.done:
                if projected.task.capability_id == "memory.opportunity-preference.v1":
                    from src.work_board.opportunity_preference_native import finalize_done
                    await finalize_done(task_id=projected.task.task_id,attempt_id=projected.attempt.attempt_id,
                        job_id=projected.attempt.workflow_run_id)
                await self._advance_linked_pipeline(projected.task)
            # The entire optional hook, including terminal-proof inspection, must
            # be isolated from the already committed ordinary task projection.
            try:
                if projected.attempt.ended_at is not None and projected.task.status in {WorkBoardStatus.done, WorkBoardStatus.blocked}:
                    # Lesson consent is distinct from execution authority. Failure
                    # to propose cannot undo or interrupt the ordinary task.
                    from src.memory.task_lessons import maybe_propose_automatic_lesson
                    await get_clock().wait_for(maybe_propose_automatic_lesson(projected.task, projected.attempt.attempt_id), timeout=5)
            except Exception as exc:
                logger.info("automatic task lesson unavailable for %s: %s", projected.task.task_id, type(exc).__name__)
            return projected

    async def _pause_general_task(self, task, attempt, projection):
        from src.work_board.channel_capture import staged_captured_source_identity
        with staged_captured_source_identity():
            if projection.get("status") != "paused" or projection.get("failure_reason") != "general_task_approval_required":
                raise BoardError("general_task_resume_binding_changed", "Exact native approval pause is required", status_code=409)
            async with self.session_provider() as db:
                # Native approval publication already committed the joint wait.
                # Read it back without applying the stale pre-publication revision.
                from src.work_board.repository import BoardAttemptProjection
                from src.workflows.general_task_guard import _current_original_sql, _assert_joint_manifest, read_manifest
                parent = await self.jobs._fetch(db, attempt.workflow_run_id)
                if read_manifest(parent) is not None:
                    parent, current_task, current_attempt, manifest = await _current_original_sql(self.jobs, db, attempt.workflow_run_id)
                    _assert_joint_manifest(parent, current_task, current_attempt, manifest)
                    if (manifest.phase != "approval_wait" or parent.status != "paused"
                        or current_task.task_id != task.task_id or current_attempt.attempt_id != attempt.attempt_id
                        or current_task.status is not WorkBoardStatus.blocked
                        or current_task.block_reason != "general_task_approval_required"
                        or current_attempt.lease_owner is not None):
                        raise DurableJobError("general_task_native_approval_pause_changed")
                    return BoardAttemptProjection(current_task, current_attempt, None)
                current_task = await db.scalar(select(WorkBoardTask).where(
                    WorkBoardTask.task_id == task.task_id))
                current_attempt = await db.get(WorkBoardAttempt, attempt.attempt_id)
                if (current_task is not None and current_attempt is not None
                    and current_task.status is WorkBoardStatus.blocked
                    and current_task.block_reason == "awaiting_approval"
                    and current_task.task_revision == task.task_revision + 1
                    and current_task.owner_principal_id == task.owner_principal_id
                    and current_task.owner_session_id == task.owner_session_id
                    and current_task.typed_input_digest == task.typed_input_digest
                    and current_task.goal_id == task.goal_id and current_task.goal_revision == task.goal_revision
                    and current_attempt.task_id == task.task_id
                    and current_attempt.workflow_run_id == projection.get("job_id") == attempt.workflow_run_id
                    and current_attempt.fencing_token == attempt.fencing_token == (projection.get("lease") or {}).get("fencing_token")
                    and current_attempt.ended_at is None and current_attempt.cancel_requested_at is None
                    and current_attempt.lease_owner is None and current_attempt.lease_expires_at is None):
                    return BoardAttemptProjection(current_task, current_attempt, None)
                return await self.repository.pause_routine_attempt_for_operator(db,
                    task.task_id, attempt.attempt_id, expected_revision=task.task_revision,
                    board_fence=attempt.fencing_token, lease_owner=attempt.lease_owner,
                    workflow_run_id=attempt.workflow_run_id,
                    durable_fence=int((projection.get("lease") or {}).get("fencing_token") or 0),
                    reason="awaiting_approval", actor_principal_id=self.runner_id,
                    actor_session_id=self.runner_session, capability_id="agent.task.v1")

    async def resume_general_task(self, owner, task_id, request):
        from src.work_board.channel_capture import staged_captured_source_identity
        with staged_captured_source_identity():
            from src.work_board.general_task_approval import prepare_resume_witness
            if self.general_tasks is None:
                raise BoardError("general_task_inactive", "Restore the task service", status_code=503)
            if request.child_job_id is not None:
                return await self._resume_native_general_task(owner, task_id, request)
            async with self.session_provider() as db:
                from src.workflows.general_task_guard import read_manifest
                if read_manifest(await self.jobs._fetch(db, request.workflow_run_id)) is not None:
                    raise BoardError("general_task_resume_binding_changed", "Native child and manifest readback are required", status_code=409)
            projection = await self.jobs.get_job(request.workflow_run_id)
            async with self.session_provider() as db:
                witness = await prepare_resume_witness(self.general_tasks, db, owner, task_id,
                    request, projection, runner_id=self.runner_id)
            # This owner CAS also reacquires the same board attempt inside one
            # serialized transaction, without consuming the tool's approval row.
            queued = await self.jobs.transition_job(request.workflow_run_id, "queued",
                expected_state="paused", expected_revision=request.workflow_revision,
                expected_fencing_token=request.fencing_token,
                reason="general_task_operator_resumed", _general_task_resume_witness=witness)
            async with self.session_provider() as db:
                task = await self.repository.get_task(db, owner, task_id)
                attempt = await db.get(WorkBoardAttempt, request.attempt_id)
            claimed = await self.jobs.claim_job(request.workflow_run_id,
                owner=f"{self.runner_id}:{attempt.attempt_id}",
                lease_seconds=await self._effective_runtime(task), expected_state="queued",
                expected_revision=queued["revision"], expected_fencing_token=request.fencing_token,
                continue_existing_attempt=True)
            parent_owner, parent_fence = _lease(claimed)
            if parent_fence != attempt.fencing_token:
                raise BoardError("stale_fence", "Original native attempt fence changed", status_code=409)
            claim = BoardDispatchClaim(task, attempt, None)
            try:
                outcome = await self._execute_registered(task, attempt, _resolve_parse_typed_input(task),
                    job_id=request.workflow_run_id, parent_runtime_owner=parent_owner,
                    parent_fence=parent_fence, runtime_seconds=await self._effective_runtime(task))
                task, attempt, parent_owner, parent_fence = await self._refresh_general_task_dispatch(task, attempt, request.workflow_run_id)
                projection = await self.jobs.get_job(request.workflow_run_id)
                if outcome.get("awaiting_approval"):
                    return (await self._pause_general_task(task, attempt, projection)).task
                if outcome.get("native_execution") and not outcome.get("verified") and task.status is WorkBoardStatus.blocked:
                    return task
                await self._settle_parent(request.workflow_run_id, parent_owner, parent_fence, outcome)
                if (blocked_task := await self._project_precontact_block(task, attempt, outcome)) is not None:
                    return blocked_task
                projection = await self.jobs.get_job(request.workflow_run_id)
                proof = self._workflow_readback(projection, request.workflow_run_id)
                if not outcome.get("verified") or projection.get("status") != "succeeded" or proof is None:
                    raise DurableJobError("general_task_readback_missing")
                return (await self._project(task, attempt, board_revision=task.task_revision,
                    status=WorkBoardStatus.review, outcome="verified", proof=proof,
                    result_refs=outcome.get("result_refs"), artifact_refs=outcome.get("artifact_refs"))).task
            except Exception:
                await self._reconcile_linked_failure(claim, request.workflow_run_id)
                raise BoardError("general_task_continuation_blocked", "Read the exact original task recovery state", status_code=409)

    async def revise_paused_general_task(self, owner, task_id, request):
        """Select the original paused parent; the fixed writer owns its CAS."""
        from src.work_board.channel_capture import staged_captured_source_identity
        with staged_captured_source_identity():
            if self.general_tasks is None:
                raise BoardError("general_task_inactive", "Task service inactive", status_code=503)
            async with self.session_provider() as db:
                task = await self.repository.get_task(db, owner, task_id)
                if task.capability_id != "agent.task.v1":
                    raise BoardError("unsupported_action", "Plan revisions apply only to a general task", status_code=422)
                if task.task_revision != request.expected_revision:
                    raise BoardError("stale_revision", "Refresh the original paused task", status_code=409)
                attempt = await db.scalar(select(WorkBoardAttempt).where(WorkBoardAttempt.task_id == task_id)
                    .order_by(WorkBoardAttempt.created_at.desc(), WorkBoardAttempt.attempt_id.desc()).limit(1))
                if attempt is None or not attempt.workflow_run_id:
                    raise BoardError("general_task_revision_unavailable", "Safely pause the original admitted task first", status_code=409)
                parent_id = attempt.workflow_run_id
            await self.jobs.revise_general_task_operator_paused_parent(parent_id,
                operator_owner=owner, request=request, service=self.general_tasks)
            task, attempt, _owner, _fence = await self._refresh_general_task_dispatch(task, attempt, parent_id)
            return task, attempt

    async def control_general_task(self, owner, task_id, *, expected_revision, action, authority_check=None, authority_commit=None):
        """Operator controls derive every native execution binding server-side."""
        from src.work_board.channel_capture import staged_captured_source_identity
        with staged_captured_source_identity():
            from src.workflows.general_task_guard import _current, _current_original_sql, _assert_joint_manifest
            from src.work_board.repository import _begin_sqlite_immediate
            if action not in {"pause", "resume"} or self.general_tasks is None:
                raise BoardError("general_task_control_unavailable", "Restore the original native task service", status_code=409)
            async with self.session_provider() as db:
                await _begin_sqlite_immediate(db)
                if authority_check is not None:
                    await authority_check(db)
                selected = await self.repository.get_task(db, owner, task_id)
                if selected.capability_id != "agent.task.v1":
                    raise BoardError("unsupported_action", "Pause and resume apply only to a native general task", status_code=422)
                attempt = await db.scalar(select(WorkBoardAttempt).where(WorkBoardAttempt.task_id == task_id)
                    .order_by(WorkBoardAttempt.created_at.desc(), WorkBoardAttempt.attempt_id.desc()).limit(1))
                if attempt is None or not attempt.workflow_run_id:
                    raise BoardError("general_task_control_unavailable", "The original native task has not been admitted", status_code=409)
                if action == 'pause':
                    parent, task, attempt, manifest = await _current_original_sql(self.jobs, db, attempt.workflow_run_id)
                else:
                    from src.workflows.general_task_guard import stage_positive_parent
                    await stage_positive_parent(self.jobs, db, attempt.workflow_run_id)
                    parent, task, attempt, manifest, _envelope = await _current(self.jobs, db, attempt.workflow_run_id)
                _assert_joint_manifest(parent, task, attempt, manifest)
                if (task.task_id != task_id or task.owner_principal_id != owner.principal_id
                    or task.owner_session_id != owner.session_id or task.task_revision != expected_revision):
                    raise BoardError("stale_revision", "Refresh the original task before this control", status_code=409)
                parent_id, parent_revision = parent.run_identity, parent.revision
                manifest_revision = manifest.manifest_revision
                if action == "resume" and manifest.phase != "operator_paused":
                    raise BoardError("general_task_control_unavailable", "Only a safely paused original task may resume", status_code=409)
            if action == "pause":
                paused = await self.jobs.pause_general_task_native_parent(parent_id, operator_owner=owner,
                    expected_task_revision=expected_revision, expected_revision=parent_revision,
                    expected_manifest_revision=manifest_revision, authority_check=authority_check,
                    authority_commit=authority_commit)
                if isinstance(paused, dict) and paused.get("cancellation", {}).get("stop_action") == "pause":
                    return paused["task"], paused["attempt"]
                task, attempt, _owner, _fence = await self._refresh_general_task_dispatch(task, attempt, parent_id)
                return task, attempt
            await self.jobs.resume_general_task_native_parent(parent_id,
                owner=f"{self.runner_id}:{attempt.attempt_id}", expected_revision=parent_revision,
                expected_manifest_revision=manifest_revision, authority_check=authority_check,
                authority_commit=authority_commit)
            task, attempt, parent_owner, parent_fence = await self._refresh_general_task_dispatch(task, attempt, parent_id)
            outcome = await self._execute_registered(task, attempt, _resolve_parse_typed_input(task), job_id=parent_id,
                parent_runtime_owner=parent_owner, parent_fence=parent_fence,
                runtime_seconds=await self._effective_runtime(task))
            task, attempt, parent_owner, parent_fence = await self._refresh_general_task_dispatch(task, attempt, parent_id)
            if outcome.get("awaiting_approval"):
                observed = await self._pause_general_task(task, attempt, await self.jobs.get_job(parent_id))
                return observed.task, observed.attempt
            if not outcome.get("verified") and task.status is WorkBoardStatus.blocked:
                return task, attempt
            await self._settle_parent(parent_id, parent_owner, parent_fence, outcome)
            projection = await self.jobs.get_job(parent_id)
            proof = self._workflow_readback(projection, parent_id)
            if not outcome.get("verified") or projection.get("status") != "succeeded" or proof is None:
                raise DurableJobError("general_task_readback_missing")
            projected = await self._project(task, attempt, board_revision=task.task_revision,
                status=WorkBoardStatus.review, outcome="verified", proof=proof,
                result_refs=outcome.get("result_refs"), artifact_refs=outcome.get("artifact_refs"))
            return projected.task, projected.attempt

    async def _project_precontact_block(self, task, attempt, outcome):
        """A resumed native step refused before any contact (#1159): the
        settled root and the card close blocked with its stable reason."""
        if (outcome.get("verified") or not outcome.get("blocked")
                or outcome.get("provider_contact_state") != "not_started"):
            return None
        reason = _stable_reason_code(_text(outcome.get("reason")))
        return (await self._project(task, attempt, board_revision=task.task_revision,
            status=WorkBoardStatus.blocked, outcome=reason, block_kind="capability", block_reason=reason,
            result_refs=outcome.get("result_refs"))).task

    async def _resume_native_general_task(self, owner, task_id, request):
        from src.work_board.channel_capture import staged_captured_source_identity
        with staged_captured_source_identity():
            from src.workflows.general_task_guard import _current, _assert_joint_manifest, child_binding
            from src.work_board.repository import _begin_sqlite_immediate
            async with self.session_provider() as db:
                from src.workflows.general_task_guard import stage_positive_parent
                await stage_positive_parent(self.jobs, db, request.workflow_run_id)
                await db.rollback()
                await _begin_sqlite_immediate(db)
                parent, task, attempt, manifest, _envelope = await _current(self.jobs, db, request.workflow_run_id)
                _assert_joint_manifest(parent, task, attempt, manifest)
                history = json.loads(parent.checkpoint_receipts_json or "[]")
                if (not isinstance(history, list) or any(isinstance(item, dict)
                    and str(item.get("checkpoint_id", "")).startswith("general:step:") for item in history)):
                    raise BoardError("general_task_legacy_intent_reconciliation",
                        "Reconcile the original historical tool intent before any continuation", status_code=409)
                child = await self.jobs._fetch(db, request.child_job_id)
                binding = child_binding(child)
                if (task.task_id != task_id or task.owner_principal_id != owner.principal_id
                    or task.owner_session_id != owner.session_id or attempt.attempt_id != request.attempt_id
                    or task.task_revision != request.expected_revision or manifest.plan_revision != request.expected_plan_revision
                    or attempt.fencing_token != request.fencing_token or parent.revision != request.workflow_revision
                    or manifest.manifest_revision != request.expected_manifest_revision
                    or binding.parent_job_id != parent.run_identity or binding.attempt_id != attempt.attempt_id
                    or manifest.phase != "approval_wait"):
                    raise BoardError("general_task_resume_binding_changed", "Refresh the exact native child approval", status_code=409)
                await self.general_tasks.validate_native_resume(db, owner, task, attempt,
                    parent, manifest, _envelope, child, binding, request)
            resumed = await self.jobs.resume_general_task_native_approval(request.child_job_id,
                operator_owner=owner, expected_task_revision=request.expected_revision,
                expected_parent_revision=request.workflow_revision,
                expected_manifest_revision=request.expected_manifest_revision, approval_id=request.approval_id,
                service=self.general_tasks, request=request)
            claim = BoardDispatchClaim(task, attempt, None)
            try:
                outcome = await self._execute_registered(task, attempt, _resolve_parse_typed_input(task),
                    job_id=request.workflow_run_id, parent_runtime_owner=f"{self.runner_id}:{attempt.attempt_id}",
                    parent_fence=request.fencing_token, runtime_seconds=await self._effective_runtime(task),
                    resume_child={"binding": binding, "runtime_owner": resumed["runtime_owner"]})
                task, attempt, parent_owner, parent_fence = await self._refresh_general_task_dispatch(task, attempt, request.workflow_run_id)
                if outcome.get("awaiting_approval"):
                    return (await self._pause_general_task(task, attempt, await self.jobs.get_job(request.workflow_run_id))).task
                if outcome.get("native_execution") and not outcome.get("verified") and task.status is WorkBoardStatus.blocked:
                    return task
                await self._settle_parent(request.workflow_run_id, parent_owner, parent_fence, outcome)
                if (blocked_task := await self._project_precontact_block(task, attempt, outcome)) is not None:
                    return blocked_task
                projection = await self.jobs.get_job(request.workflow_run_id)
                proof = self._workflow_readback(projection, request.workflow_run_id)
                if not outcome.get("verified") or projection.get("status") != "succeeded" or proof is None:
                    raise DurableJobError("general_task_readback_missing")
                return (await self._project(task, attempt, board_revision=task.task_revision,
                    status=WorkBoardStatus.review, outcome="verified", proof=proof,
                    result_refs=outcome.get("result_refs"), artifact_refs=outcome.get("artifact_refs"))).task
            except Exception:
                await self._reconcile_linked_failure(claim, request.workflow_run_id)
                raise BoardError("general_task_continuation_blocked", "Inspect the original native task; never replay an uncertain child", status_code=409)

    async def _pause_routine_for_operator(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        projection: Mapping[str, Any],
        *,
        reason: str,
    ) -> BoardAttemptProjection:
        """Release the board lease while a routine waits for human review."""

        if reason not in {
            "awaiting_approval",
            "awaiting_publication_preview",
            "awaiting_publication_approval",
            "external_mutation_grant_required",
        }:
            raise BoardError("routine_wait_reason_invalid", "The routine is not waiting for an operator decision")
        lease = _as_mapping(projection.get("lease"))
        raw_fence = lease.get("fencing_token", projection.get("fencing_token", attempt.fencing_token))
        try:
            durable_fence = int(raw_fence or attempt.fencing_token)
        except (TypeError, ValueError, OverflowError) as exc:
            raise BoardError("routine_wait_fence_invalid", "The durable routine fence is malformed") from exc
        async with self.session_provider() as db:
            return await self.repository.pause_routine_attempt_for_operator(
                db,
                task.task_id,
                attempt.attempt_id,
                expected_revision=int(task.task_revision),
                board_fence=int(attempt.fencing_token),
                lease_owner=attempt.lease_owner,
                workflow_run_id=str(attempt.workflow_run_id or ""),
                durable_fence=durable_fence,
                reason=reason,
                actor_principal_id=self.runner_id,
                actor_session_id=self.runner_session,
            )

    async def _pause_repo_repair_for_operator(
        self,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        projection: Mapping[str, Any],
        *,
        reason: str,
    ) -> BoardAttemptProjection:
        """Release the board lease while private repair source awaits consent."""

        if reason not in {"repo_repair_code_egress_review", "review_repo_repair_proposal"}:
            raise BoardError("repo_repair_wait_reason_invalid", "The repository repair is not waiting for an operator decision")
        lease = _as_mapping(projection.get("lease"))
        try:
            durable_fence = int(lease.get("fencing_token") or projection.get("fencing_token") or attempt.fencing_token)
        except (TypeError, ValueError, OverflowError) as exc:
            raise BoardError("repo_repair_wait_fence_invalid", "The durable repair fence is malformed") from exc
        async with self.session_provider() as db:
            return await self.repository.pause_routine_attempt_for_operator(
                db,
                task.task_id,
                attempt.attempt_id,
                expected_revision=int(task.task_revision),
                board_fence=int(attempt.fencing_token),
                lease_owner=attempt.lease_owner,
                workflow_run_id=str(attempt.workflow_run_id or ""),
                durable_fence=durable_fence,
                reason=reason,
                actor_principal_id=self.runner_id,
                actor_session_id=self.runner_session,
                capability_id="engineering.repo-repair.v1",
            )

    async def resume_routine_attempt_for_operator_recovery(
        self,
        owner: WorkBoardOwner,
        task: WorkBoardTask,
        attempt: WorkBoardAttempt,
        parent_projection: Mapping[str, Any],
        *,
        expected_revision: int,
    ) -> BoardAttemptProjection:
        """Reacquire the same board attempt before an approved routine resumes."""

        lease = _as_mapping(parent_projection.get("lease"))
        failure_reason = _text(parent_projection.get("failure_reason"))
        parent_status = _status(parent_projection)
        approval_wait = parent_status == "awaiting_approval" and task.block_reason == "awaiting_approval"
        publication_wait = (
            parent_status == "blocked"
            and failure_reason in {"awaiting_publication_preview", "awaiting_publication_approval"}
            and task.block_reason in {
                "awaiting_publication_preview",
                "awaiting_publication_approval",
                "external_mutation_grant_required",
            }
        )
        if (
            not (approval_wait or publication_wait)
            or task.status is not WorkBoardStatus.blocked
            or attempt.ended_at is not None
            or attempt.lease_owner is not None
            or attempt.lease_expires_at is not None
            or str(attempt.workflow_run_id or "") != str(parent_projection.get("job_id") or "")
        ):
            raise BoardError("routine_recovery_not_ready", "The durable routine is not in an explicit publication wait")
        if approval_wait:
            authority = (
                _as_mapping(parent_projection.get("declared_authority"))
            )
            approval_id = _text(authority.get("approval_id"))
            approval = await _resolve_approval_repository().get(approval_id) if approval_id else None
            if str(getattr(approval, "status", "") or "") != "approved":
                raise BoardError("approval_not_current", "Resolve the exact routine approval before resuming")
        try:
            previous_fence = int(lease.get("fencing_token") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise BoardError("routine_wait_fence_invalid", "The durable routine fence is malformed") from exc
        if previous_fence <= 0 or int(attempt.fencing_token) != previous_fence:
            raise BoardError("stale_fence", "The suspended board attempt does not match the blocked workflow fence")
        lease_seconds = await self._effective_runtime(task)
        async with self.session_provider() as db:
            return await self.repository.resume_routine_attempt_for_operator_recovery(
                db,
                task.task_id,
                attempt.attempt_id,
                expected_revision=int(expected_revision),
                previous_fence=previous_fence,
                next_fence=previous_fence + 1,
                lease_owner=self.runner_id,
                lease_seconds=lease_seconds,
                workflow_run_id=str(attempt.workflow_run_id or ""),
                actor_principal_id=owner.principal_id,
                actor_session_id=owner.session_id,
            )

    async def _project_blocked(
        self,
        claim: BoardDispatchClaim,
        block_kind: str,
        reason: str,
    ) -> None:
        try:
            try:
                current = await self._refresh_claim(claim)
            except Exception:
                current = claim
            await self._project(
                current.task,
                current.attempt,
                board_revision=current.task.task_revision,
                status=WorkBoardStatus.blocked,
                outcome=_stable_reason_code(block_kind),
                block_kind=_stable_reason_code(block_kind),
                block_reason=_stable_reason_code(
                    reason,
                    fallback=_stable_reason_code(block_kind),
                ),
                result_refs=[{"reason_code": _stable_reason_code(block_kind)}],
            )
        except Exception:
            logger.exception("failed to project blocked board task %s", claim.task.task_id)


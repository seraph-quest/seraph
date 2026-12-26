"""Routine invocation, step execution, publication, recovery, and rollback mixin."""

from __future__ import annotations

import hashlib
import uuid

from typing import Any, Mapping, TYPE_CHECKING, cast

from sqlalchemy import update
from sqlalchemy.engine import CursorResult
from sqlmodel import col, select

from src.db import engine as db_engine
from src.db.models import Goal, GuardianDecisionPacket, GuardianRoutine
from src.extensions.github_followthrough import GitHubFollowthroughError, PrepareRequest
from src.workflows.routine_contracts import (
    RoutineError,
    RoutineExecuteRequest,
    RoutineInvokeRequest,
    RoutinePublicationRequest,
    RoutineRollbackRequest,
)
from src.workflows.routine_steps import RoutineStepContext, guardian_watch_run
from src.workflows.routines_helpers import (
    _as_mapping,
    ROUTINE_CAPABILITY_VERSION,
    ROUTINE_DEADLINE_SECONDS,
    ROUTINE_INVOKE_TOOL,
    _child_job_id,
    _dump,
    _expected_publication_job_id,
    _job_checkpoint,
    _load,
    _now,
    _owner_matches,
    _publication_binding_checkpoint,
    _remaining_runtime_seconds,
    _routine_reason_code,
    _safe_invocation_uuid,
    _sha,
)

if TYPE_CHECKING:
    from src.workflows.routines_helpers import _RoutineServiceHost as _RoutineSelf


class RoutineExecutionMixin:
    """RoutineExecutionMixin methods for RoutineService."""

    async def invoke(
        self: _RoutineSelf,
        routine_id: str,
        req: RoutineInvokeRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        work_board_idempotency_key: str | None = None,
        work_board_task_id: str | None = None,
        work_board_parent_handoff_context: list[dict[str, Any]] | None = None,
        work_board_parent_handoff_digest: str | None = None,
        runtime_seconds: int = ROUTINE_DEADLINE_SECONDS,
    ) -> dict[str, Any]:
        from src.workflows import routines as _r
        invocation_uuid = _safe_invocation_uuid(req.invocation_uuid)
        if work_board_idempotency_key is not None and not str(work_board_idempotency_key).strip():
            raise RoutineError("work_board_binding_invalid")
        parent_handoff_context = list(work_board_parent_handoff_context or [])
        parent_handoff_digest = str(work_board_parent_handoff_digest or "")
        if parent_handoff_context:
            encoded_handoffs = _dump(parent_handoff_context)
            if (
                work_board_idempotency_key is None
                or not work_board_task_id
                or len(encoded_handoffs.encode("utf-8")) > 32_768
                or _sha(encoded_handoffs) != parent_handoff_digest
                or any(
                    not isinstance(item, dict)
                    or item.get("status") != "verified"
                    or item.get("child_task_id") != work_board_task_id
                    for item in parent_handoff_context
                )
            ):
                raise RoutineError("work_board_handoff_binding_invalid")
        elif parent_handoff_digest:
            raise RoutineError("work_board_handoff_binding_invalid")
        routine = await self._routine(routine_id, owner_principal_id)
        self._require_routine_owner_session(routine, owner_session_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        try:
            requested_version = int(req.version)
            current_version = int(routine.current_version or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RoutineError("routine_version_not_current") from exc
        if requested_version != current_version:
            raise RoutineError("routine_version_not_current")
        # A replay is read-only, but it must use the same current-version
        # selection gate as a new admission.  Otherwise an old invocation
        # could be returned or resumed after a newer routine version became
        # current.
        if work_board_task_id is None:
            existing_receipt = await self._replay_existing_board_invocation(
                routine_id=routine_id,
                req=req,
                invocation_uuid=invocation_uuid,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
            if existing_receipt is not None:
                return existing_receipt
        if routine.revision != req.expected_routine_revision or routine.state != "active":
            raise RoutineError("routine_not_active_or_stale")
        version = await self._version(routine_id, req.version)
        if not version.installed_package_digest:
            raise RoutineError("routine_version_not_installed")
        # Installation approval is durable, but package governance may have
        # changed since the version was installed.  Re-read the current
        # package review immediately before admitting a new invocation.
        package = self._package_readback(
            owner_principal_id,
            owner_session_id,
            routine_id,
            int(req.version),
            version.installed_package_digest,
        )
        if package.get("status") != "active" or package.get("digest") != version.installed_package_digest:
            raise RoutineError("package_review_required")
        watch = await _r.source_watch_service.get_watch(
            req.source_watch_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        if watch is None or watch.get("goal_id") != req.goal_id:
            raise RoutineError("source_watch_not_owned", status_code=404)
        if str(watch.get("state") or "") != "active":
            raise RoutineError("source_watch_not_active", status_code=409)
        if (
            int(watch.get("goal_revision", 0)) != int(req.expected_goal_revision)
            or int(watch.get("plan_revision", 0)) != int(req.expected_watch_revision)
        ):
            raise RoutineError("source_watch_revision_stale")
        async with db_engine.get_session() as db:
            goal = (await db.execute(select(Goal).where(Goal.id == req.goal_id))).scalars().first()
            if (
                goal is None
                or str(goal.owner_principal_id or "") != owner_principal_id
                or str(goal.owner_session_id or "") != owner_session_id
                or int(goal.revision or 0) != int(req.expected_goal_revision)
                or str(getattr(goal.status, "value", goal.status) or "") != "active"
            ):
                raise RoutineError("goal_binding_stale")
        provenance = _load(version.source_provenance_json, {})
        if work_board_task_id is None:
            # Direct operator invocation is a board intent.  Capability and
            # credential checks run again in the managed dispatcher, where a
            # missing route/credential can become a visible Blocked task
            # instead of disappearing as an HTTP-only failure.
            return await self._create_board_invocation_task(
                routine=routine,
                version=version,
                req=req,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                provenance=provenance,
            )
        connection = await _r.GitHubFollowthroughService().get_connection(owner_principal_id)
        if connection.get("mode") != "active":
            raise RoutineError("github_connection_not_active")
        fixed_repository = str(provenance.get("source_repository") or "")
        if fixed_repository and connection.get("repository") != fixed_repository:
            raise RoutineError("github_connection_repository_changed")
        job_id = f"routine-invocation:{routine_id}:{invocation_uuid}"
        authority = {
            "principal": owner_principal_id,
            "owner_kind": "user",
            "session_id": owner_session_id,
            "goal_owner_principal_id": owner_principal_id,
            "goal_owner_session_id": owner_session_id,
            "routine_id": routine_id,
            "routine_revision": routine.revision,
            "routine_version": req.version,
            "workflow_sha256": version.workflow_sha256,
            "runbook_sha256": version.runbook_sha256,
            "package_digest": version.installed_package_digest,
            "source_watch_id": req.source_watch_id,
            "source_watch_revision": req.expected_watch_revision,
            "github_connection_id": connection.get("id"),
            "github_connection_revision": connection.get("revision"),
            "github_repository": connection.get("repository"),
            "github_action": provenance.get("source_action"),
            "github_target": provenance.get("source_target"),
            "invocation_uuid": invocation_uuid,
            "capability_id": ROUTINE_CAPABILITY_VERSION,
            "budget_microusd": 0,
        }
        invocation_inputs = {
            "routine_id": routine_id,
            "routine_version": req.version,
            "source_watch_id": req.source_watch_id,
            "source_watch_revision": req.expected_watch_revision,
            "invocation_uuid": invocation_uuid,
        }
        if parent_handoff_context:
            invocation_inputs["parent_handoff_context"] = parent_handoff_context
            invocation_inputs["parent_handoff_digest"] = parent_handoff_digest
            authority["parent_handoff_digest"] = parent_handoff_digest
        job = await self._admit_user_job(
            job_id=job_id,
            job_kind="routine_invocation",
            idempotency_key=f"{owner_principal_id}:{routine_id}:{invocation_uuid}",
            inputs=invocation_inputs,
            authority=authority,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            goal_id=req.goal_id,
            goal_revision=req.expected_goal_revision,
            plan_revision=int(watch.get("plan_revision") or 1),
            candidate_id=None,
            work_board_idempotency_key=work_board_idempotency_key,
            runtime_seconds=runtime_seconds,
        )
        receipt = _as_mapping(job.get("receipt"))
        deduped = receipt.get("status") == "deduped"
        durable_authority = _as_mapping(job.get("declared_authority"))
        durable_approval_id = str(durable_authority.get("approval_id") or "") or None
        if deduped:
            # The durable row is authoritative for retries.  Never create or
            # replace an approval for a terminal, running, or already-held
            # invocation that won the idempotency race.
            if (
                job.get("status") == "running"
                and not durable_approval_id
                and not any(isinstance(item, Mapping) for item in (job.get("effects") or []))
            ):
                # A process can stop after the exact board binding is
                # claimed but before the approval row is created.  Reuse the
                # same leased durable run and create the one canonical
                # approval; no capability step or external effect is replayed.
                approval_id = await self._hold_approval(
                    job,
                    tool_name=ROUTINE_INVOKE_TOOL,
                    summary=f"Run guardian routine {routine_id} for goal {req.goal_id}",
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                )
                return {
                    "status": "awaiting_approval",
                    "job_id": str(job.get("job_id") or job_id),
                    "approval_id": approval_id,
                    "deduped": True,
                    "preview": {"routine_id": routine_id, "routine_revision": routine.revision, "version": req.version, "goal_id": req.goal_id, "goal_revision": req.expected_goal_revision, "source_watch_id": req.source_watch_id, "source_watch_revision": req.expected_watch_revision, "package_digest": version.installed_package_digest, "steps": ["guardian_watch_run", "github_followthrough"]},
                }
            return {
                "status": job.get("status"),
                "job_id": str(job.get("job_id") or job_id),
                "approval_id": durable_approval_id,
                "result": job.get("result"),
                "deduped": True,
                "preview": {"routine_id": routine_id, "routine_revision": routine.revision, "version": req.version, "goal_id": req.goal_id, "goal_revision": req.expected_goal_revision, "source_watch_id": req.source_watch_id, "source_watch_revision": req.expected_watch_revision, "package_digest": version.installed_package_digest, "steps": ["guardian_watch_run", "github_followthrough"]},
            }
        if job.get("status") == "awaiting_approval":
            # A repository implementation may return the existing row without
            # the explicit dedupe receipt.  Its persisted authority still
            # wins, and a second approval must not be created.
            return {
                "status": job.get("status"),
                "job_id": str(job.get("job_id") or job_id),
                "approval_id": durable_approval_id,
                "result": job.get("result"),
                "deduped": True,
                "preview": {"routine_id": routine_id, "routine_revision": routine.revision, "version": req.version, "goal_id": req.goal_id, "goal_revision": req.expected_goal_revision, "source_watch_id": req.source_watch_id, "source_watch_revision": req.expected_watch_revision, "package_digest": version.installed_package_digest, "steps": ["guardian_watch_run", "github_followthrough"]},
            }
        approval_id = await self._hold_approval(job, tool_name=ROUTINE_INVOKE_TOOL, summary=f"Run guardian routine {routine_id} for goal {req.goal_id}", owner_principal_id=owner_principal_id, owner_session_id=owner_session_id)
        return {"status": "awaiting_approval", "job_id": job_id, "approval_id": approval_id, "preview": {"routine_id": routine_id, "routine_revision": routine.revision, "version": req.version, "goal_id": req.goal_id, "goal_revision": req.expected_goal_revision, "source_watch_id": req.source_watch_id, "source_watch_revision": req.expected_watch_revision, "package_digest": version.installed_package_digest, "steps": ["guardian_watch_run", "github_followthrough"]}}

    async def execute_invocation(self: _RoutineSelf, routine_id: str, job_id: str, req: RoutineExecuteRequest, *, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
        from src.workflows import routines as _r
        routine = await self._require_active_routine(
            routine_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            expected_revision=req.expected_routine_revision,
        )
        job = await _r.durable_job_repository.get_job(job_id)
        if not job or job.get("job_kind") != "routine_invocation" or not _owner_matches(job, owner_principal_id, owner_session_id):
            raise RoutineError("routine_invocation_not_owned", status_code=404)
        authority = _as_mapping(job.get("declared_authority"))
        try:
            bound_version = int(authority.get("routine_version") or 0)
            current_version = int(routine.current_version or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RoutineError("routine_version_not_current") from exc
        if bound_version <= 0 or bound_version != current_version:
            return await self._block_parent_for_recovery_prerequisite(
                job,
                reason_code="routine_version_not_current",
            )
        # The approval is bound to the package selected when the parent was
        # admitted.  Re-read that exact version and lifecycle pointer before
        # consuming the approval; a revoke/quarantine after admission must
        # leave the parent recoverably blocked without starting M1.
        try:
            await self._require_active_package_binding(
                routine_id,
                version=authority.get("routine_version"),
                expected_digest=str(authority.get("package_digest") or ""),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        except RoutineError as exc:
            if exc.code in {
                "package_review_required",
                "routine_version_not_installed",
                "routine_version_binding_invalid",
            }:
                return await self._block_parent_for_recovery_prerequisite(
                    job,
                    reason_code=exc.code,
                )
            raise
        queued = await self._resume_approval(job, req.approval_id, owner_principal_id=owner_principal_id, owner_session_id=owner_session_id)
        claimed = await _r.durable_job_repository.claim_job(job_id, owner=f"routine:{job_id}", expected_revision=queued.get("revision"), expected_fencing_token=(queued.get("lease") or {}).get("fencing_token"), lease_seconds=_remaining_runtime_seconds(job))
        parent_lease = claimed.get("lease") or {}
        parent_fence = int(parent_lease.get("fencing_token") or 0)
        parent_revision = int(claimed.get("revision") or 0)
        authority = _as_mapping(claimed.get("declared_authority"))
        try:
            bound_routine_revision = int(authority.get("routine_revision") or 0)
            resumed_bound_version = int(authority.get("routine_version") or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RoutineError("routine_revision_binding_invalid") from exc
        try:
            resumed_routine = await self._require_active_routine(
                routine_id,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                expected_revision=bound_routine_revision,
            )
            if resumed_bound_version <= 0 or int(resumed_routine.current_version or 0) != resumed_bound_version:
                raise RoutineError("routine_version_not_current")
        except RoutineError as exc:
            await _r.durable_job_repository.cancel_job(
                job_id,
                owner=str(parent_lease.get("owner") or "") or None,
                fencing_token=parent_fence or None,
                expected_revision=parent_revision,
                reason=exc.code,
            )
            raise
        try:
            # Close the race between approval consumption/claim and child
            # admission.  The source-watch child is never allowed to run from
            # a package that was revoked while the parent was being resumed.
            await self._require_active_package_binding(
                routine_id,
                version=authority.get("routine_version"),
                expected_digest=str(authority.get("package_digest") or ""),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        except RoutineError:
            await _r.durable_job_repository.cancel_job(
                job_id,
                owner=str(parent_lease.get("owner") or "") or None,
                fencing_token=parent_fence or None,
                expected_revision=parent_revision,
                reason="package_review_required",
            )
            raise
        watch_id = str(authority.get("source_watch_id") or "")
        watch_revision = int(authority.get("source_watch_revision") or 0)
        invocation_uuid = str(authority.get("invocation_uuid") or "")
        if not watch_id or not invocation_uuid or watch_revision <= 0:
            raise RoutineError("routine_invocation_binding_missing")
        watch_child_id = _child_job_id(invocation_uuid, "watch")
        watch_child = await self._admit_child_job(
            claimed,
            child_id=watch_child_id,
            step_id="guardian_watch_run",
            inputs={
                "routine_invocation_job_id": job_id,
                "source_watch_id": watch_id,
                "source_watch_revision": watch_revision,
                "invocation_uuid": invocation_uuid,
            },
            authority={
                "routine_id": routine_id,
                "routine_revision": bound_routine_revision,
                "routine_version": authority.get("routine_version"),
                "source_watch_id": watch_id,
                "source_watch_revision": watch_revision,
                "invocation_uuid": invocation_uuid,
            },
        )
        if watch_child.get("status") != "running":
            raise RoutineError("routine_watch_child_not_running")
        parent_checkpoint = await _r.durable_job_repository.record_checkpoint(
            job_id,
            checkpoint_id="routine:watch_child_recorded",
            state={"step_id": "guardian_watch_run", "child_job_id": watch_child_id, "watch_id": watch_id},
            checkpoint_payload={"step_id": "guardian_watch_run", "child_job_id": watch_child_id, "watch_id": watch_id, "watch_revision": watch_revision},
            safe=True,
            owner=str(parent_lease.get("owner") or ""),
            fencing_token=parent_fence,
            expected_revision=parent_revision,
        )
        child_lease = watch_child.get("lease") or {}
        context = RoutineStepContext(
            principal_id=owner_principal_id,
            session_id=owner_session_id,
            lease_owner=str(child_lease.get("owner") or ""),
            fencing_token=int(child_lease.get("fencing_token") or 0),
            runtime_job_id=job_id,
        )
        # M1 owns source observation and its own local-write approval.  Never
        # manufacture that approval from the routine approval.
        try:
            await self._require_active_package_binding(
                routine_id,
                version=authority.get("routine_version"),
                expected_digest=str(authority.get("package_digest") or ""),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
            result = await guardian_watch_run(
                job_id,
                child_job_id=watch_child_id,
                context=context,
                service=self,
            )
        except RoutineError as exc:
            child_current = await _r.durable_job_repository.get_job(watch_child_id)
            if child_current and child_current.get("status") == "running":
                await self._settle_child(
                    child_current,
                    result={"status": "blocked", "reason_code": exc.code},
                    status="blocked",
                    reason=exc.code,
                )
            current = await _r.durable_job_repository.get_job(job_id)
            if current and current.get("status") == "running":
                parent_lease = current.get("lease") or {}
                await _r.durable_job_repository.transition_job(
                    job_id,
                    "blocked",
                    owner=parent_lease.get("owner"),
                    fencing_token=parent_lease.get("fencing_token"),
                    expected_revision=current.get("revision"),
                    reason=exc.code,
                    result={
                        "learning": "no_learning",
                        "reason_code": exc.code,
                        "recovery_action": "restore_prerequisite",
                    },
                    result_summary="routine package is no longer current before source-watch execution",
                )
            return {
                "status": "blocked",
                "job_id": job_id,
                "child_job_id": watch_child_id,
                "reason_code": exc.code,
                "recovery_action": "restore_prerequisite",
                "learning": "no_learning",
            }
        except Exception as exc:
            child_current = await _r.durable_job_repository.get_job(watch_child_id)
            if child_current and child_current.get("status") == "running":
                await self._settle_child(
                    child_current,
                    result={"status": "blocked", "reason_code": type(exc).__name__},
                    status="blocked",
                    reason="watch_child_dispatch_failed",
                )
            current = await _r.durable_job_repository.get_job(job_id)
            if current and current.get("status") == "running":
                parent_lease = current.get("lease") or {}
                await _r.durable_job_repository.transition_job(
                    job_id,
                    "blocked",
                    owner=parent_lease.get("owner"),
                    fencing_token=parent_lease.get("fencing_token"),
                    expected_revision=current.get("revision"),
                    reason="watch_child_dispatch_failed",
                    result={"learning": "no_learning", "child_job_id": watch_child_id, "reason_code": type(exc).__name__},
                    result_summary="the persisted watch child could not be dispatched",
                )
            return {"status": "blocked", "job_id": job_id, "child_job_id": watch_child_id, "learning": "no_learning"}
        m1_status = str(result.get("status") or "blocked")
        parent_current = await _r.durable_job_repository.get_job(job_id) or parent_checkpoint
        if result.get("status") in {"no_change", "rebaseline_initialized"}:
            await self._finalize_parent(
                parent_current,
                result={
                    "watch_child_job_id": watch_child_id,
                    "m1_job_id": result.get("job_id"),
                    "status": result.get("status"),
                },
                reason=str(result.get("status")),
            )
            return {"status": result.get("status"), "job_id": job_id, "learning": "no_learning", "publication": "skipped"}
        current = await _r.durable_job_repository.get_job(job_id)
        if current and current.get("status") == "running":
            parent_lease = current.get("lease") or {}
            child_reason = "awaiting_child_approval" if m1_status == "awaiting_approval" else "watch_child_completed"
            await _r.durable_job_repository.record_checkpoint(
                job_id,
                checkpoint_id="routine:watch_readback_verified" if m1_status == "succeeded" else "routine:watch_child_blocked",
                state={"step_id": "guardian_watch_run", "child_job_id": watch_child_id, "status": m1_status},
                checkpoint_payload={
                    "step_id": "guardian_watch_run",
                    "child_job_id": watch_child_id,
                    "status": m1_status,
                    "m1_job_id": result.get("m1_job_id") or result.get("job_id"),
                    "packet_id": result.get("packet_id"),
                    "approval_id": result.get("approval_id"),
                    "reason_code": result.get("reason_code"),
                },
                safe=True,
                owner=str(parent_lease.get("owner") or ""),
                fencing_token=int(parent_lease.get("fencing_token") or 0),
                expected_revision=current.get("revision"),
            )
            current = await _r.durable_job_repository.get_job(job_id) or current
            parent_lease = current.get("lease") or {}
            if m1_status not in {"succeeded", "awaiting_publication_preview"}:
                await _r.durable_job_repository.transition_job(
                    job_id,
                    "blocked",
                    owner=parent_lease.get("owner"),
                    fencing_token=parent_lease.get("fencing_token"),
                    expected_revision=current.get("revision"),
                    reason=child_reason,
                    result={"learning": "no_learning", "child_job_id": watch_child_id, "child": {"status": m1_status}},
                    result_summary=child_reason,
                )
                return {"status": "blocked", "job_id": job_id, "child_job_id": watch_child_id, "child": result, "learning": "no_learning"}
            current = await _r.durable_job_repository.get_job(job_id) or current
            parent_lease = current.get("lease") or {}
            await _r.durable_job_repository.transition_job(
                job_id,
                "blocked",
                owner=parent_lease.get("owner"),
                fencing_token=parent_lease.get("fencing_token"),
                expected_revision=current.get("revision"),
                reason="awaiting_publication_preview",
                result={"learning": "no_learning", "child_job_id": watch_child_id, "child": {"status": m1_status}},
                result_summary="fresh M3 publication preview is required",
            )
        return {"status": "awaiting_publication_preview", "job_id": job_id, "child_job_id": watch_child_id, "child": result, "learning": "no_learning"}

    async def execute_generated_step(
        self: _RoutineSelf,
        routine_invocation_job_id: str,
        step_id: str,
        *,
        context: RoutineStepContext,
    ) -> dict[str, Any]:
        """Execute one fixed generated workflow step through the same child CAS.

        Generated workflow files are declarative; they do not receive generic
        service handles or caller-supplied arguments. The invocation ID is
        resolved to the owner-bound routine parent, then to the deterministic
        M1 or M3 child before dispatch.
        """
        from src.workflows import routines as _r

        if not isinstance(context, RoutineStepContext):
            raise PermissionError("generated routine step requires trusted runtime context")
        requested_parent_id = str(routine_invocation_job_id or "").strip()
        if not requested_parent_id or context.runtime_job_id != requested_parent_id:
            raise PermissionError("routine runtime parent mismatch")
        if step_id not in {"guardian_watch_run", "github_followthrough"}:
            raise RoutineError("routine_step_not_allowed", status_code=422)
        parent = await _r.durable_job_repository.get_job(str(routine_invocation_job_id).strip())
        if (
            not parent
            or parent.get("job_kind") != "routine_invocation"
            or not _owner_matches(parent, context.principal_id, context.session_id)
        ):
            raise RoutineError("routine_invocation_not_running")
        if parent.get("status") != "running":
            # A generated workflow may be resumed after the M1 child has
            # blocked on its own approval or after the M3 preview was created.
            # Only the persisted parent/checkpoint path may reopen it; callers
            # cannot supply a new child identity or mutable destination.
            if step_id != "github_followthrough" or parent.get("status") != "blocked":
                return {
                    "status": parent.get("status") or "blocked",
                    "job_id": str(routine_invocation_job_id),
                    "reason_code": "routine_invocation_not_running",
                    "operator_visible": True,
                    "learning": "no_learning",
                }
            parent = await self._claim_parent_for_recovery(
                parent,
                owner_principal_id=context.principal_id,
                owner_session_id=context.session_id,
            )
        authority = _as_mapping(parent.get("declared_authority"))
        if step_id == "github_followthrough":
            from src.extensions.github_consent import require_followthrough_consent
            await require_followthrough_consent(principal=context.principal_id, root=context.session_id,
                action=authority.get("github_action"), repository=authority.get("github_repository"),
                revision=authority.get("github_connection_revision"))
        routine_id = str(authority.get("routine_id") or "")
        routine_revision = int(authority.get("routine_revision") or 0)
        invocation_uuid = str(authority.get("invocation_uuid") or "")
        if not routine_id or routine_revision <= 0 or not invocation_uuid:
            raise RoutineError("routine_invocation_binding_missing")
        await self._require_active_routine(
            routine_id,
            owner_principal_id=context.principal_id,
            owner_session_id=context.session_id,
            expected_revision=routine_revision,
        )
        child_suffix = "watch" if step_id == "guardian_watch_run" else "publication"
        child_id = _child_job_id(invocation_uuid, child_suffix)
        parent_lease = _as_mapping(parent.get("lease"))
        if (
            str(parent_lease.get("owner") or "") != str(context.lease_owner or "")
            or int(parent_lease.get("fencing_token") or 0) != int(context.fencing_token or 0)
        ):
            # This invocation context belongs to a worker that lost the
            # parent lease.  Leave any child owned by the replacement worker
            # untouched and return a durable-looking operator receipt rather
            # than dispatching from stale authority.
            return {
                "status": "blocked",
                "job_id": str(routine_invocation_job_id),
                "child_job_id": child_id,
                "reason_code": "routine_parent_fence_stale",
                "recovery": "retry_current_invocation",
                "operator_action": "recover_or_cancel",
                "operator_visible": True,
                "learning": "no_learning",
            }
        child = await _r.durable_job_repository.get_job(child_id)
        if child is None:
            if step_id == "github_followthrough":
                watch_checkpoint = _job_checkpoint(parent, "routine:watch_readback_verified")
                if not watch_checkpoint or str(watch_checkpoint.get("status") or "") != "succeeded":
                    return {
                        "status": "awaiting_child_approval",
                        "job_id": str(routine_invocation_job_id),
                        "child_job_id": child_id,
                        "reason_code": "awaiting_child_approval",
                        "operator_visible": True,
                        "learning": "no_learning",
                    }
                parent_lease = _as_mapping(parent.get("lease"))
                await _r.durable_job_repository.record_checkpoint(
                    str(routine_invocation_job_id),
                    checkpoint_id="routine:publication_required",
                    state={"step_id": step_id, "child_job_id": child_id, "status": "awaiting_publication_preview"},
                    checkpoint_payload={"step_id": step_id, "child_job_id": child_id, "status": "awaiting_publication_preview"},
                    safe=True,
                    owner=str(parent_lease.get("owner") or ""),
                    fencing_token=int(parent_lease.get("fencing_token") or 0),
                    expected_revision=parent.get("revision"),
                )
                latest_parent = await _r.durable_job_repository.get_job(str(routine_invocation_job_id)) or parent
                raw_latest_lease = latest_parent.get("lease")
                latest_lease: Mapping[str, Any] = raw_latest_lease if isinstance(raw_latest_lease, Mapping) else parent_lease
                if latest_parent.get("status") == "running":
                    await _r.durable_job_repository.transition_job(
                        str(routine_invocation_job_id),
                        "blocked",
                        owner=str(latest_lease.get("owner") or ""),
                        fencing_token=int(latest_lease.get("fencing_token") or 0),
                        expected_revision=latest_parent.get("revision"),
                        reason="awaiting_publication_preview",
                        result={"learning": "no_learning", "child_job_id": child_id},
                        result_summary="fresh M3 publication preview is required",
                    )
                return {
                    "status": "awaiting_publication_preview",
                    "job_id": str(routine_invocation_job_id),
                    "child_job_id": child_id,
                    "reason_code": "awaiting_publication_preview",
                    "operator_visible": True,
                    "learning": "no_learning",
                }
            child = await self._admit_child_job(
                parent,
                child_id=child_id,
                step_id=step_id,
                inputs={
                    "routine_invocation_job_id": str(routine_invocation_job_id),
                    "invocation_uuid": invocation_uuid,
                },
                authority={
                    "routine_id": routine_id,
                    "routine_revision": routine_revision,
                    "routine_version": authority.get("routine_version"),
                    "source_watch_id": authority.get("source_watch_id"),
                    "source_watch_revision": authority.get("source_watch_revision"),
                    "invocation_uuid": invocation_uuid,
                },
            )
        else:
            parent_lease = _as_mapping(parent.get("lease"))
            child_parent_fence = int(child.get("parent_fencing_token") or 0)
            current_parent_fence = int(parent_lease.get("fencing_token") or 0)
            if (
                parent.get("status") != "running"
                or child_parent_fence <= 0
                or child_parent_fence != current_parent_fence
            ) and child.get("status") in {
                "accepted",
                "queued",
                "running",
                "awaiting_approval",
                "blocked",
            }:
                if step_id == "github_followthrough":
                    # M3 is a separately admitted durable job.  A stale
                    # wrapper-child fence therefore cannot justify cancelling
                    # the approved publication: recovery must first inspect
                    # the M3 effect ledger and either adopt the approval-held
                    # child under the current parent fence or reconcile an
                    # uncertain outcome.  Block the parent durably while
                    # leaving M3 and the wrapper evidence available.
                    prepared = _publication_binding_checkpoint(child) or {}
                    return await self._block_parent_for_publication_adoption(
                        parent,
                        reason_code="routine_parent_fence_stale",
                        child_job_id=child_id,
                        m3_job_id=str(prepared.get("m3_job_id") or ""),
                    )
                return await self._cancel_stale_child(
                    child,
                    parent=parent,
                    step_id=step_id,
                )
        if child.get("status") == "blocked" and step_id == "github_followthrough":
            prepared = _job_checkpoint(child, "routine-child:prepared") or {}
            if prepared.get("m3_job_id"):
                resumed = await _r.durable_job_repository.resume_job(
                    str(child["job_id"]),
                    expected_revision=child.get("revision"),
                    reason="routine_followthrough_resume",
                )
                if resumed.get("status") == "queued":
                    child = await _r.durable_job_repository.claim_job(
                        str(child["job_id"]),
                        owner=f"routine-child:{child['job_id']}",
                        expected_revision=resumed.get("revision"),
                        expected_fencing_token=(resumed.get("lease") or {}).get("fencing_token"),
                        lease_seconds=_remaining_runtime_seconds(parent),
                    )
        if child.get("status") != "running":
            if child.get("status") in {"succeeded", "degraded", "cancelled", "blocked", "failed"}:
                return {"status": child.get("status"), "child_job_id": child_id, "recovery": "terminal_child"}
            raise RoutineError("routine_child_not_running")
        lease = _as_mapping(child.get("lease"))
        child_context = RoutineStepContext(
            principal_id=context.principal_id,
            session_id=context.session_id,
            lease_owner=str(lease.get("owner") or ""),
            fencing_token=int(lease.get("fencing_token") or 0),
            external_mutation_granted=context.external_mutation_granted,
            runtime_job_id=str(routine_invocation_job_id),
        )
        if step_id == "guardian_watch_run":
            result = await self.execute_watch_step(child_id, context=child_context)
            latest_parent = await _r.durable_job_repository.get_job(str(routine_invocation_job_id)) or parent
            if latest_parent.get("status") == "running":
                parent_lease = _as_mapping(latest_parent.get("lease"))
                m1_status = str(result.get("status") or "blocked")
                if m1_status in {"no_change", "rebaseline_initialized"}:
                    await self._finalize_parent(
                        latest_parent,
                        result={
                            "watch_child_job_id": child_id,
                            "m1_job_id": result.get("job_id"),
                            "status": m1_status,
                        },
                        reason=m1_status,
                    )
                else:
                    checkpoint_id = "routine:watch_readback_verified" if m1_status == "succeeded" else "routine:watch_child_blocked"
                    checkpoint = await _r.durable_job_repository.record_checkpoint(
                        str(routine_invocation_job_id),
                        checkpoint_id=checkpoint_id,
                        state={"step_id": step_id, "child_job_id": child_id, "status": m1_status},
                        checkpoint_payload={
                            "step_id": step_id,
                            "child_job_id": child_id,
                            "status": m1_status,
                            "m1_job_id": result.get("m1_job_id") or result.get("job_id"),
                            "packet_id": result.get("packet_id"),
                            "approval_id": result.get("approval_id"),
                            "reason_code": result.get("reason_code"),
                        },
                        safe=True,
                        owner=str(parent_lease.get("owner") or ""),
                        fencing_token=int(parent_lease.get("fencing_token") or 0),
                        expected_revision=latest_parent.get("revision"),
                    )
                    current_parent = await _r.durable_job_repository.get_job(str(routine_invocation_job_id)) or checkpoint
                    raw_current_lease = current_parent.get("lease")
                    current_lease: Mapping[str, Any] = raw_current_lease if isinstance(raw_current_lease, Mapping) else parent_lease
                    await _r.durable_job_repository.transition_job(
                        str(routine_invocation_job_id),
                        "blocked",
                        owner=str(current_lease.get("owner") or ""),
                        fencing_token=int(current_lease.get("fencing_token") or 0),
                        expected_revision=current_parent.get("revision"),
                        reason=("awaiting_child_approval" if m1_status == "awaiting_approval" else "awaiting_publication_preview" if m1_status == "succeeded" else "watch_child_blocked"),
                        result={"learning": "no_learning", "child_job_id": child_id, "child": {"status": m1_status}},
                        result_summary="generated routine watch step requires the next guarded boundary",
                    )
            return result
        result = await self.execute_followthrough_step(child_id, context=child_context)
        latest_parent = await _r.durable_job_repository.get_job(str(routine_invocation_job_id)) or parent
        if latest_parent.get("status") == "running":
            m3_status = str(result.get("status") or "blocked")
            if m3_status == "succeeded":
                await self._finalize_parent(
                    latest_parent,
                    result={
                        "publication_child_job_id": child_id,
                        "m3_job_id": result.get("m3_job_id") or result.get("job_id"),
                        "status": m3_status,
                        "remote_id": result.get("remote_id"),
                        "browser_url": result.get("remote_url"),
                    },
                    reason="publication_readback_verified",
                )
            elif m3_status in {"unknown_external_effect", "cost_liability"}:
                parent_lease = _as_mapping(latest_parent.get("lease"))
                await _r.durable_job_repository.transition_job(
                    str(routine_invocation_job_id),
                    m3_status,
                    owner=str(parent_lease.get("owner") or ""),
                    fencing_token=int(parent_lease.get("fencing_token") or 0),
                    expected_revision=latest_parent.get("revision"),
                    reason="publication_requires_reconciliation",
                    result={"learning": "no_learning", "child_job_id": child_id, "m3_job_id": result.get("m3_job_id") or result.get("job_id"), "operator_action": "reconcile_or_cancel"},
                    result_summary="publication outcome is uncertain and requires M3 reconciliation",
                )
            else:
                parent_lease = _as_mapping(latest_parent.get("lease"))
                if m3_status == "blocked":
                    result = {
                        **dict(result),
                        "recovery": "reconcile_or_cancel",
                        "operator_action": "reconcile_or_cancel",
                    }
                await _r.durable_job_repository.transition_job(
                    str(routine_invocation_job_id),
                    "blocked",
                    owner=str(parent_lease.get("owner") or ""),
                    fencing_token=int(parent_lease.get("fencing_token") or 0),
                    expected_revision=latest_parent.get("revision"),
                    reason="awaiting_publication_approval" if m3_status == "awaiting_approval" else "publication_requires_reconciliation" if m3_status == "blocked" else "publication_child_blocked",
                    result={"learning": "no_learning", "child_job_id": child_id, "m3_job_id": result.get("m3_job_id") or result.get("job_id"), "operator_action": "reconcile_or_cancel" if m3_status == "blocked" else None},
                    result_summary="publication remains pending or blocked",
                )
        return result

    async def execute_watch_step(self: _RoutineSelf, job_id: str, *, context: Any) -> dict[str, Any]:
        from src.workflows import routines as _r
        if not isinstance(context, RoutineStepContext):
            raise PermissionError("routine watch step requires trusted runtime context")
        child = await self._owned_child(job_id, step_id="guardian_watch_run", context=context)
        authority = _as_mapping(child.get("declared_authority"))
        watch_id = str(authority.get("source_watch_id") or "")
        watch_revision = int(authority.get("source_watch_revision") or 0)
        if not watch_id or watch_revision <= 0:
            raise RoutineError("routine_watch_child_binding_missing")
        await self._record_child_checkpoint(child, checkpoint_id="routine-child:dispatch_started", payload={"step_id": "guardian_watch_run", "watch_id": watch_id})
        try:
            result = await _r.source_watch_service.run_watch(
                watch_id,
                occurrence_id=job_id,
                expected_plan_revision=watch_revision,
                expected_owner_session_id=context.session_id,
            )
        except Exception as exc:
            result = {"status": "blocked", "reason_code": type(exc).__name__, "job_id": job_id}
        status = str(result.get("status") or "blocked")
        child_status = {
            "no_change": "succeeded",
            "rebaseline_initialized": "succeeded",
            "succeeded": "succeeded",
            "degraded": "degraded",
            # The approval belongs to M1's own durable job.  Reusing it for
            # this child would be an approval-boundary violation, so retain a
            # blocked child receipt until recovery observes M1's outcome.
            "awaiting_approval": "blocked",
            "blocked": "blocked",
        }.get(status, "blocked")
        safe_result = dict(result)
        safe_result["m1_job_id"] = result.get("job_id")
        settled = await self._settle_child(child, result=safe_result, status=child_status, reason=status)
        return {**safe_result, "child_job_id": job_id, "child_status": settled.get("status")}

    async def execute_followthrough_step(self: _RoutineSelf, job_id: str, *, context: Any) -> dict[str, Any]:
        from src.workflows import routines as _r
        if not isinstance(context, RoutineStepContext):
            raise PermissionError("routine follow-through step requires trusted runtime context")
        child = await self._owned_child(job_id, step_id="github_followthrough", context=context)
        authority = _as_mapping(child.get("declared_authority"))
        prepared_checkpoint = _publication_binding_checkpoint(child) or {}
        m3_job_id = str(authority.get("m3_job_id") or prepared_checkpoint.get("m3_job_id") or "")
        if not m3_job_id:
            raise RoutineError("routine_followthrough_child_binding_missing")
        await self._record_child_checkpoint(child, checkpoint_id="routine-child:dispatch_started", payload={"step_id": "github_followthrough", "m3_job_id": m3_job_id})
        try:
            result = await _r.GitHubFollowthroughService().execute(
                owner_principal_id=context.principal_id,
                job_id=m3_job_id,
                owner_session_id=context.session_id,
                external_mutation_granted=context.external_mutation_granted,
            )
        except Exception as exc:
            result = {"status": "blocked", "reason_code": _routine_reason_code(exc), "job_id": m3_job_id}
        status = str(result.get("status") or "blocked")
        child_status = {
            "succeeded": "succeeded",
            "degraded": "degraded",
            "unknown_external_effect": "unknown_external_effect",
            "cost_liability": "cost_liability",
            "awaiting_approval": "blocked",
            "blocked": "blocked",
            "cancelled": "cancelled",
        }.get(status, "blocked")
        settled = await self._settle_child(child, result=result, status=child_status, reason=status)
        return {**dict(result), "child_job_id": job_id, "m3_job_id": m3_job_id, "child_status": settled.get("status")}

    async def _claim_parent_for_recovery(
        self: _RoutineSelf,
        job: Mapping[str, Any],
        *,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any]:
        from src.workflows import routines as _r
        if not _owner_matches(job, owner_principal_id, owner_session_id):
            raise RoutineError("routine_invocation_not_owned", status_code=404)
        current = dict(job)
        if current.get("status") == "blocked":
            resumed = await _r.durable_job_repository.resume_job(
                str(current["job_id"]),
                expected_revision=current.get("revision"),
                reason="routine_recovery_resume",
            )
            current = resumed
        if current.get("status") == "queued":
            current = await _r.durable_job_repository.claim_job(
                str(current["job_id"]),
                owner=f"routine:{current['job_id']}",
                expected_revision=current.get("revision"),
                expected_fencing_token=(current.get("lease") or {}).get("fencing_token"),
                lease_seconds=_remaining_runtime_seconds(current),
            )
        if current.get("status") != "running":
            raise RoutineError("routine_parent_not_recoverable")
        return current

    async def _reacquire_parent_after_child(
        self: _RoutineSelf,
        previous: Mapping[str, Any],
        *,
        routine_id: str,
        owner_principal_id: str,
        owner_session_id: str,
    ) -> dict[str, Any] | None:
        """Renew or reacquire the parent fence before a post-child write.

        Child execution is awaited work. During that wait a stale recovery,
        pause, or another worker may replace the parent lease. Re-reading the
        parent and heartbeating the same fence keeps the following checkpoint
        or transition bound to the worker that actually ran the child; a
        blocked parent is resumed through the normal queued claim path.
        """
        from src.workflows import routines as _r

        job_id = str(previous.get("job_id") or "")
        latest = await _r.durable_job_repository.get_job(job_id) if job_id else None
        if not latest or not _owner_matches(latest, owner_principal_id, owner_session_id):
            return None
        authority = _as_mapping(latest.get("declared_authority"))
        if str(authority.get("routine_id") or "") != str(routine_id):
            return None
        try:
            routine_revision = int(authority.get("routine_revision") or 0)
        except (TypeError, ValueError):
            return None
        if routine_revision <= 0:
            return None
        try:
            await self._require_active_routine(
                routine_id,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                expected_revision=routine_revision,
            )
        except RoutineError:
            return None
        if latest.get("status") == "blocked":
            try:
                return await self._claim_parent_for_recovery(
                    latest,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                )
            except RoutineError:
                return None
        if latest.get("status") != "running":
            return None
        previous_lease = _as_mapping(previous.get("lease"))
        latest_lease = _as_mapping(latest.get("lease"))
        owner = str(latest_lease.get("owner") or "")
        fencing_token = int(latest_lease.get("fencing_token") or 0)
        if (
            owner != str(previous_lease.get("owner") or "")
            or fencing_token != int(previous_lease.get("fencing_token") or 0)
            or not owner
            or fencing_token <= 0
        ):
            return None
        try:
            return await _r.durable_job_repository.heartbeat_job(
                job_id,
                owner=owner,
                fencing_token=fencing_token,
                lease_seconds=_remaining_runtime_seconds(previous),
                expected_state="running",
                expected_revision=latest.get("revision"),
                expected_fencing_token=fencing_token,
            )
        except Exception:
            return None

    async def _publication_adoptable(self: _RoutineSelf, invocation_uuid: str) -> bool:
        """Whether this invocation's publication step would only adopt an admitted M3 job (read-only, #1335).

        Mirrors the adoption branches of ``prepare_publication``: an existing
        publication child whose prepared or adoption checkpoint names an M3 job
        that exists. Reads only; a malformed binding is left to those branches.
        """
        from src.workflows import routines as _r
        try:
            child_id = _child_job_id(invocation_uuid, "publication")
        except (TypeError, ValueError):
            return False
        child = await _r.durable_job_repository.get_job(child_id)
        if child is None:
            return False
        for checkpoint in (_job_checkpoint(child, "routine-child:prepared"), _publication_binding_checkpoint(child)):
            m3_job_id = str((checkpoint or {}).get("m3_job_id") or "")
            if m3_job_id and await _r.durable_job_repository.get_job(m3_job_id):
                return True
        return False

    async def prepare_publication(
        self: _RoutineSelf,
        routine_id: str,
        job_id: str,
        req: RoutinePublicationRequest,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        external_mutation_granted: bool = False,
    ) -> dict[str, Any]:
        """Prepare exactly one fixed M3 destination from the persisted watch child."""
        from src.workflows import routines as _r

        routine = await self._routine(routine_id, owner_principal_id)
        parent = await _r.durable_job_repository.get_job(job_id)
        if (
            not parent
            or parent.get("job_kind") != "routine_invocation"
            or not _owner_matches(parent, owner_principal_id, owner_session_id)
        ):
            raise RoutineError("routine_invocation_not_owned", status_code=404)
        authority = _as_mapping(parent.get("declared_authority"))
        try:
            routine_revision = int(authority.get("routine_revision") or 0)
        except (TypeError, ValueError) as exc:
            raise RoutineError("routine_revision_binding_invalid") from exc
        await self._require_active_routine(
            routine_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            expected_revision=routine_revision,
        )
        expected_package = str(authority.get("package_digest") or "")
        package = self._package_readback(
            owner_principal_id,
            owner_session_id,
            routine_id,
            int(authority.get("routine_version") or 0),
            expected_package,
        )
        if package.get("status") != "active" or package.get("digest") != expected_package:
            raise RoutineError("package_review_required")
        watch_checkpoint = _job_checkpoint(parent, "routine:watch_readback_verified")
        if not watch_checkpoint or str(watch_checkpoint.get("status") or "") != "succeeded":
            raise RoutineError("routine_watch_readback_required")
        packet_id = str(watch_checkpoint.get("packet_id") or "")
        m1_job_id = str(watch_checkpoint.get("m1_job_id") or "")
        if not packet_id or not m1_job_id:
            raise RoutineError("routine_watch_provenance_missing")
        m1_job = await _r.durable_job_repository.get_job(m1_job_id)
        if not _r._verified_readback(m1_job):
            raise RoutineError("routine_watch_readback_required")
        async with db_engine.get_session() as db:
            packet = (
                await db.execute(select(GuardianDecisionPacket).where(GuardianDecisionPacket.id == packet_id))
            ).scalars().first()
            if packet is None or packet.status != "succeeded" or packet.verification_status != "passed":
                raise RoutineError("routine_watch_packet_not_verified")
            if packet.goal_id != parent.get("goal_id") or int(packet.goal_revision) != int(parent.get("goal_revision") or 0):
                raise RoutineError("routine_watch_goal_changed")
            if str(packet.dossier_artifact_id or "") == "" or str(packet.dossier_sha256 or "") == "":
                raise RoutineError("routine_dossier_missing")
            db.expunge(packet)
        provenance = _load((await self._version(routine_id, int(authority.get("routine_version") or 0))).source_provenance_json, {})
        action = str(authority.get("github_action") or provenance.get("source_action") or "")
        repository = str(authority.get("github_repository") or provenance.get("source_repository") or "")
        target = str(authority.get("github_target") or provenance.get("source_target") or "")
        if action not in {"create_issue", "create_comment"} or not repository or not target:
            raise RoutineError("routine_destination_binding_missing")
        from src.extensions.github_consent import require_followthrough_consent
        await require_followthrough_consent(principal=owner_principal_id, root=owner_session_id,
            action=action, repository=repository, revision=authority.get("github_connection_revision"))
        connection = await _r.GitHubFollowthroughService().get_connection(owner_principal_id)
        if (
            connection.get("mode") != "active"
            or connection.get("repository") != repository
            or str(connection.get("id") or "") != str(authority.get("github_connection_id") or "")
            or int(connection.get("revision") or 0) != int(authority.get("github_connection_revision") or 0)
        ):
            raise RoutineError("github_connection_binding_changed")
        # #1335: new GitHub work needs the GitHub seam. Decided read-only, before the
        # parent is reclaimed (which would spend one of its attempts): a recovery
        # that only adopts an already-admitted publication is never refused; any
        # other publication step is refused here with nothing written. The
        # publication's own admission decides again inside its insert (``prepare``).
        from src.runtime_plugins.github_seam import UNAVAILABLE_CODE as _GITHUB_UNAVAILABLE, available as _github_available
        if not _github_available() and not await self._publication_adoptable(
                str(authority.get("invocation_uuid") or "")):
            raise RoutineError(_GITHUB_UNAVAILABLE, status_code=503)
        current = await self._claim_parent_for_recovery(parent, owner_principal_id=owner_principal_id, owner_session_id=owner_session_id)
        await self._require_active_routine(
            routine_id,
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
            expected_revision=routine_revision,
        )
        invocation_uuid = str(authority.get("invocation_uuid") or "")
        publication_child_id = _child_job_id(invocation_uuid, "publication")
        # Derive the M3 identity before the external prepare call.  Persisting
        # this identity on the M4 child lets pause/revoke and restart recovery
        # adopt an approval-held M3 job even if the process dies between the
        # M3 admission and the later binding checkpoint.
        operation_uuid = str(uuid.uuid5(uuid.UUID(invocation_uuid), "seraph:guardian-routine:publication"))
        expected_m3_job_id = _expected_publication_job_id(owner_principal_id, operation_uuid)
        existing_child = await _r.durable_job_repository.get_job(publication_child_id)
        if existing_child is not None:
            checkpoint = _job_checkpoint(existing_child, "routine-child:prepared")
            if checkpoint and checkpoint.get("m3_job_id"):
                m3_job_id = str(checkpoint["m3_job_id"])
                if m3_job_id != expected_m3_job_id:
                    raise RoutineError("routine_publication_binding_conflict")
                m3_job = await _r.durable_job_repository.get_job(m3_job_id) or {}
                if not m3_job:
                    # The prior prepare may have crashed before M3 admission;
                    # retain the deterministic child and let the idempotent
                    # prepare below recreate the missing durable job.
                    checkpoint = None
                else:
                    existing_m3 = await _r.GitHubFollowthroughService()._prepare_job_response(m3_job)
                    latest_parent = await _r.durable_job_repository.get_job(job_id) or current
                    if latest_parent.get("status") == "running":
                        latest_parent, existing_child = await self._persist_adopted_publication_checkpoints(
                            latest_parent,
                            existing_child,
                            publication_child_id=publication_child_id,
                            m3_job_id=m3_job_id,
                            m3_job=m3_job,
                        )
                        parent_lease = latest_parent.get("lease") or {}
                        await _r.durable_job_repository.transition_job(
                            job_id,
                            "blocked",
                            owner=parent_lease.get("owner"),
                            fencing_token=parent_lease.get("fencing_token"),
                            expected_revision=latest_parent.get("revision"),
                            reason="awaiting_publication_approval" if m3_job.get("status") != "succeeded" else "publication_readback_pending",
                            result={"learning": "no_learning", "publication_child_job_id": publication_child_id, "m3_job_id": m3_job_id},
                            result_summary="existing publication child is authoritative",
                        )
                    return {"status": existing_m3.get("status"), "child_job_id": publication_child_id, "m3": existing_m3}
            adoption = _publication_binding_checkpoint(existing_child)
            if adoption and adoption.get("m3_job_id"):
                m3_job_id = str(adoption["m3_job_id"])
                if m3_job_id != expected_m3_job_id:
                    raise RoutineError("routine_publication_binding_conflict")
                m3_job = await _r.durable_job_repository.get_job(m3_job_id) or {}
                if m3_job:
                    existing_m3 = await _r.GitHubFollowthroughService()._prepare_job_response(m3_job)
                    latest_parent = await _r.durable_job_repository.get_job(job_id) or current
                    if latest_parent.get("status") == "running":
                        latest_parent, existing_child = await self._persist_adopted_publication_checkpoints(
                            latest_parent,
                            existing_child,
                            publication_child_id=publication_child_id,
                            m3_job_id=m3_job_id,
                            m3_job=m3_job,
                        )
                        parent_lease = latest_parent.get("lease") or {}
                        await _r.durable_job_repository.transition_job(
                            job_id,
                            "blocked",
                            owner=parent_lease.get("owner"),
                            fencing_token=parent_lease.get("fencing_token"),
                            expected_revision=latest_parent.get("revision"),
                            reason="awaiting_publication_approval" if m3_job.get("status") != "succeeded" else "publication_readback_pending",
                            result={"learning": "no_learning", "publication_child_job_id": publication_child_id, "m3_job_id": m3_job_id},
                            result_summary="adopted publication child is authoritative",
                        )
                    return {"status": existing_m3.get("status"), "child_job_id": publication_child_id, "m3": existing_m3, "recovery": "adopted"}
        child = await self._admit_child_job(
            current,
            child_id=publication_child_id,
            step_id="github_followthrough",
            inputs={"routine_invocation_job_id": job_id, "invocation_uuid": invocation_uuid},
            authority={
                "routine_id": routine_id,
                "routine_revision": routine_revision,
                "routine_version": authority.get("routine_version"),
                "package_digest": authority.get("package_digest"),
                "invocation_uuid": invocation_uuid,
                "source_watch_id": authority.get("source_watch_id"),
                "github_connection_id": connection.get("id"),
                "github_connection_revision": int(connection.get("revision") or 0),
                "github_repository": repository,
                "github_action": action,
                "m3_job_id": expected_m3_job_id,
                "publication_operation_uuid": operation_uuid,
            },
        )
        # M3 creates its own durable approval job.  Record the deterministic
        # identity before crossing that boundary so a crash after M3 admission
        # can be adopted by pause/revoke/recovery instead of becoming an
        # unowned approval reservation.
        child = await self._record_child_checkpoint(
            child,
            checkpoint_id="routine-child:adoption_pending",
            payload={
                "m3_job_id": expected_m3_job_id,
                "publication_operation_uuid": operation_uuid,
                "status": "prepare_pending",
            },
        )
        child_lease = child.get("lease") or {}
        child_context = RoutineStepContext(
            principal_id=owner_principal_id,
            session_id=owner_session_id,
            lease_owner=str(child_lease.get("owner") or ""),
            fencing_token=int(child_lease.get("fencing_token") or 0),
            runtime_job_id=job_id,
        )
        # M3 derives the publication job and its approval from this stable
        # UUID.  The routine stores only the resulting child identity and
        # never embeds the publication body in its reusable files.
        try:
            issue_number: int | None = None
            if action == "create_comment":
                try:
                    issue_number = int(target)
                except (TypeError, ValueError) as exc:
                    raise RoutineError("routine_comment_target_invalid", status_code=422) from exc
            publication_request = PrepareRequest(
                conversation_id=owner_session_id,
                goal_id=str(parent.get("goal_id")),
                goal_revision=int(parent.get("goal_revision") or 0),
                dossier_artifact_id=str(packet.dossier_artifact_id),
                dossier_sha256=str(packet.dossier_sha256),
                connection_revision=int(connection.get("revision") or 0),
                action=action,
                title=req.title if action == "create_issue" else None,
                body=req.body,
                issue_number=issue_number,
                idempotency_key=operation_uuid,
            )
            prepared = await _r.GitHubFollowthroughService().prepare(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                external_mutation_granted=external_mutation_granted,
                request=publication_request,
            )
        except Exception as exc:
            await self._settle_child(child, result={"status": "blocked", "reason_code": _routine_reason_code(exc)}, status="blocked", reason="publication_prepare_blocked")
            latest_parent = await _r.durable_job_repository.get_job(job_id) or current
            if latest_parent.get("status") == "running":
                parent_lease = latest_parent.get("lease") or {}
                await _r.durable_job_repository.transition_job(
                    job_id,
                    "blocked",
                    owner=parent_lease.get("owner"),
                    fencing_token=parent_lease.get("fencing_token"),
                    expected_revision=latest_parent.get("revision"),
                    reason="publication_prepare_blocked",
                    result={"learning": "no_learning", "publication_child_job_id": publication_child_id, "reason_code": _routine_reason_code(exc)},
                    result_summary="publication preparation is blocked",
                )
            if isinstance(exc, GitHubFollowthroughError):
                raise RoutineError(exc.code, str(exc), status_code=exc.status_code) from exc
            raise
        m3_job_id = str(prepared.get("job_id") or "")
        if not m3_job_id:
            await self._settle_child(child, result={"status": "blocked", "reason_code": "m3_job_id_missing"}, status="blocked", reason="publication_prepare_blocked")
            raise RoutineError("publication_child_missing")
        if m3_job_id != expected_m3_job_id:
            cancellation = await self._cancel_m3_job_safely(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                m3_job_id=m3_job_id,
            )
            await self._settle_child(
                child,
                result={
                    "status": "blocked",
                    "reason_code": "routine_publication_binding_conflict",
                    "m3_job_id": m3_job_id,
                    "operator_action": cancellation.get("operator_action") if not cancellation.get("ok") else None,
                },
                status="blocked",
                reason="routine_publication_binding_conflict",
            )
            latest_parent = await _r.durable_job_repository.get_job(job_id) or current
            if latest_parent.get("status") == "running":
                parent_lease = latest_parent.get("lease") or {}
                await _r.durable_job_repository.transition_job(
                    job_id,
                    "blocked",
                    owner=parent_lease.get("owner"),
                    fencing_token=parent_lease.get("fencing_token"),
                    expected_revision=latest_parent.get("revision"),
                    reason="routine_publication_binding_conflict",
                    result={
                        "learning": "no_learning",
                        "publication_child_job_id": publication_child_id,
                        "m3_job_id": m3_job_id,
                        "operator_action": cancellation.get("operator_action") if not cancellation.get("ok") else "reconcile_or_cancel",
                    },
                    result_summary="M3 returned a job identity different from the deterministic routine binding",
                )
            raise RoutineError("routine_publication_binding_conflict")
        current = await _r.durable_job_repository.get_job(job_id) or current
        # ``prepare`` creates an M3 durable job before M4 records its own
        # binding.  If pause/revoke won the race, cancel that M3 reservation
        # immediately; otherwise it would be invisible to the routine scan.
        if current.get("status") != "running":
            await self._cancel_m3_job_safely(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                m3_job_id=m3_job_id,
            )
            return {
                "status": current.get("status"),
                "child_job_id": publication_child_id,
                "m3_job_id": m3_job_id,
                "recovery": "parent_not_running",
                "learning": "no_learning",
            }
        parent_lease = current.get("lease") or {}
        try:
            await _r.durable_job_repository.record_checkpoint(
                job_id,
                checkpoint_id="routine:publication_child_recorded",
                state={"step_id": "github_followthrough", "child_job_id": publication_child_id, "m3_job_id": m3_job_id},
                checkpoint_payload={"step_id": "github_followthrough", "child_job_id": publication_child_id, "m3_job_id": m3_job_id, "approval_id": prepared.get("approval_id")},
                safe=True,
                owner=str(parent_lease.get("owner") or ""),
                fencing_token=int(parent_lease.get("fencing_token") or 0),
                expected_revision=current.get("revision"),
            )
            child = await _r.durable_job_repository.get_job(publication_child_id) or child
            child = await self._record_child_checkpoint(
                child,
                checkpoint_id="routine-child:prepared",
                payload={
                    "m3_job_id": m3_job_id,
                    "publication_operation_uuid": operation_uuid,
                    "approval_id": prepared.get("approval_id"),
                    "status": prepared.get("status"),
                },
            )
        except Exception as exc:
            await self._cancel_m3_job_safely(
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                m3_job_id=m3_job_id,
            )
            raise RoutineError("routine_publication_binding_lost", str(exc)) from exc
        child_current = await _r.durable_job_repository.get_job(publication_child_id) or child
        if str(prepared.get("status") or "") == "awaiting_approval":
            await self._settle_child(child_current, result={"status": "awaiting_approval", "approval_id": prepared.get("approval_id"), "m3_job_id": m3_job_id}, status="blocked", reason="awaiting_publication_approval")
            current = await _r.durable_job_repository.get_job(job_id) or current
            parent_lease = current.get("lease") or {}
            await _r.durable_job_repository.transition_job(
                job_id,
                "blocked",
                owner=parent_lease.get("owner"),
                fencing_token=parent_lease.get("fencing_token"),
                expected_revision=current.get("revision"),
                reason="awaiting_publication_approval",
                result={"learning": "no_learning", "child_job_id": publication_child_id, "m3_job_id": m3_job_id},
                result_summary="fresh M3 publication approval is required",
            )
        return {"status": prepared.get("status"), "child_job_id": publication_child_id, "m3": prepared}

    async def _finalize_parent(
        self: _RoutineSelf,
        parent: Mapping[str, Any],
        *,
        result: Mapping[str, Any],
        reason: str,
    ) -> dict[str, Any]:
        from src.workflows import routines as _r
        current = await _r.durable_job_repository.get_job(str(parent["job_id"])) or dict(parent)
        if current.get("status") != "running":
            return current
        lease = current.get("lease") or {}
        owner = str(lease.get("owner") or "")
        fence = int(lease.get("fencing_token") or 0)
        source_run_id = str(result.get("m3_job_id") or result.get("m1_job_id") or "")
        if not source_run_id:
            raise RoutineError("routine_verified_child_readback_missing", status_code=409)
        source_run = await _r.durable_job_repository.get_job(source_run_id)
        source_effect = next(
            (
                item
                for item in reversed(source_run.get("effects", []) if source_run else [])
                if isinstance(item, Mapping)
                and item.get("receipt_kind") == "readback"
                and item.get("status") == "succeeded"
                and item.get("reconciled") is True
                and isinstance(item.get("details"), Mapping)
                and item["details"].get("verified") is True
            ),
            None,
        )
        if source_run is None or source_run.get("status") != "succeeded" or source_effect is None:
            raise RoutineError("routine_verified_child_readback_missing", status_code=409)
        source_effect_details = source_effect.get("details")
        source_effect_details = source_effect_details if isinstance(source_effect_details, Mapping) else {}
        source_readback_id = str(
            source_effect.get("readback_id") or source_effect_details.get("readback_id") or ""
        )
        source_verified_at = str(
            source_effect.get("verified_at") or source_effect_details.get("verified_at") or ""
        )
        source_digest = str(
            source_effect.get("content_sha256")
            or source_effect.get("target_digest")
            or source_effect_details.get("content_sha256")
            or ""
        )
        if not source_readback_id or not source_verified_at or not source_digest:
            raise RoutineError("routine_verified_child_readback_missing", status_code=409)
        safe = {
            key: result.get(key)
            for key in ("watch_child_job_id", "publication_child_job_id", "m1_job_id", "m3_job_id", "packet_id", "status", "remote_id", "browser_url")
            if result.get(key) is not None
        }
        safe["learning"] = "no_learning"
        source_proof = {
            "workflow_run_id": source_run_id,
            "readback_id": source_readback_id,
            "verified_at": source_verified_at,
            "content_sha256": source_digest,
            "target_path": str(source_effect.get("target_path") or ""),
            "effect_type": str(source_effect.get("effect_type") or ""),
        }
        digest = _sha(_dump({"reason": reason, **safe, "source_readback": source_proof}))
        routine_readback_id = "routine-readback:" + hashlib.sha256(
            f"{current.get('job_id')}:{source_readback_id}".encode("utf-8")
        ).hexdigest()[:32]
        routine_verified_at = _now().isoformat()
        effect = await _r.durable_job_repository.record_effect(
            str(parent["job_id"]),
            effect_type="guardian_routine_outcome",
            target_path=f"routine:{(current.get('declared_authority') or {}).get('routine_id')}",
            target_digest=digest,
            status="succeeded",
            details={
                "verified": True,
                "learning": "no_learning",
                "reason": reason,
                "source_readback": source_proof,
                **safe,
            },
            owner=owner,
            fencing_token=fence,
            expected_revision=current.get("revision"),
        )
        readback = await _r.durable_job_repository.record_readback(
            str(parent["job_id"]),
            target_path=f"routine:{(current.get('declared_authority') or {}).get('routine_id')}",
            effect_id=(effect.get("receipt") or {}).get("effect_id"),
            effect_type="guardian_routine_outcome",
            target_digest=digest,
            content_sha256=digest,
            readback_id=routine_readback_id,
            verified_at=routine_verified_at,
            status="succeeded",
            details={
                "verified": True,
                "learning": "no_learning",
                "reason": reason,
                "readback_id": routine_readback_id,
                "verified_at": routine_verified_at,
                "source_readback": source_proof,
                **safe,
            },
            owner=owner,
            fencing_token=fence,
            expected_revision=effect.get("revision"),
        )
        finalized = await _r.durable_job_repository.record_checkpoint(
            str(parent["job_id"]),
            checkpoint_id="routine:finalized",
            state={"reason": reason, **safe},
            checkpoint_payload={"reason": reason, **safe},
            safe=True,
            owner=owner,
            fencing_token=fence,
            expected_revision=readback.get("revision"),
        )
        return await _r.durable_job_repository.transition_job(
            str(parent["job_id"]),
            "succeeded",
            owner=owner,
            fencing_token=fence,
            expected_revision=finalized.get("revision"),
            result=safe,
            result_summary=reason,
        )

    async def _block_parent_for_recovery_prerequisite(
        self: _RoutineSelf,
        parent: Mapping[str, Any],
        *,
        reason_code: str,
        recovery_action: str = "restore_prerequisite",
    ) -> dict[str, Any]:
        """Leave a routine parent visibly blocked after a failed recheck."""
        from src.workflows import routines as _r

        job_id = str(parent.get("job_id") or "")
        current = await _r.durable_job_repository.get_job(job_id) if job_id else None
        current = current or dict(parent)
        if current.get("status") in {"running", "awaiting_approval", "accepted", "queued"}:
            lease = _as_mapping(current.get("lease"))
            try:
                current = await _r.durable_job_repository.transition_job(
                    job_id,
                    "blocked",
                    owner=str(lease.get("owner") or "") or None,
                    fencing_token=int(lease.get("fencing_token") or 0) or None,
                    expected_revision=current.get("revision"),
                    reason=reason_code,
                    result={
                        "learning": "no_learning",
                        "reason_code": reason_code,
                        "recovery_action": recovery_action,
                    },
                    result_summary="routine recovery prerequisite is no longer current",
                )
            except Exception:
                current = await _r.durable_job_repository.get_job(job_id) or current
        return {
            "status": current.get("status") or "blocked",
            "job_id": job_id,
            "reason_code": reason_code,
            "recovery_action": recovery_action,
            "operator_visible": True,
            "learning": "no_learning",
        }

    async def _block_parent_for_publication_adoption(
        self: _RoutineSelf,
        parent: Mapping[str, Any],
        *,
        reason_code: str,
        child_job_id: str,
        m3_job_id: str,
    ) -> dict[str, Any]:
        """Leave an unadoptable publication visibly blocked for reconciliation."""
        from src.workflows import routines as _r

        parent_id = str(parent.get("job_id") or "")
        current = await _r.durable_job_repository.get_job(parent_id) if parent_id else None
        current = current or dict(parent)
        if current.get("status") == "running":
            lease = _as_mapping(current.get("lease"))
            try:
                current = await _r.durable_job_repository.transition_job(
                    parent_id,
                    "blocked",
                    owner=str(lease.get("owner") or ""),
                    fencing_token=int(lease.get("fencing_token") or 0),
                    expected_revision=current.get("revision"),
                    reason="routine_publication_adoption_requires_reconciliation",
                    result={
                        "learning": "no_learning",
                        "reason_code": reason_code,
                        "publication_child_job_id": child_job_id,
                        "m3_job_id": m3_job_id,
                        "operator_action": "reconcile_or_cancel",
                    },
                    result_summary="publication recovery could not prove a safe child adoption",
                )
            except Exception:
                current = await _r.durable_job_repository.get_job(parent_id) or current
        return {
            "status": current.get("status") or "blocked",
            "job_id": parent_id,
            "child_job_id": child_job_id,
            "m3_job_id": m3_job_id,
            "reason_code": reason_code,
            "recovery": "reconcile_or_cancel",
            "operator_action": "reconcile_or_cancel",
            "operator_visible": True,
            "learning": "no_learning",
        }

    async def recover(
        self: _RoutineSelf,
        routine_id: str,
        job_id: str,
        *,
        owner_principal_id: str,
        owner_session_id: str,
        external_mutation_granted: bool = False,
    ) -> dict[str, Any]:
        from src.workflows import routines as _r
        routine = await self._routine(routine_id, owner_principal_id)
        if str(routine.owner_session_id or "") != str(owner_session_id or ""):
            raise RoutineError("routine_owner_session_mismatch", status_code=403)
        job = await _r.durable_job_repository.get_job(job_id)
        if not job or job.get("job_kind") != "routine_invocation" or not _owner_matches(job, owner_principal_id, owner_session_id):
            raise RoutineError("routine_invocation_not_owned", status_code=404)
        if job.get("status") in {"succeeded", "degraded", "cancelled", "unknown_external_effect", "cost_liability"}:
            return {"status": job.get("status"), "job_id": job_id, "recovery": "terminal_receipt", "operator_visible": True}
        authority = _as_mapping(job.get("declared_authority"))
        try:
            await self._require_active_routine(
                routine_id,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
                expected_revision=int(authority.get("routine_revision") or routine.revision),
            )
            await self._require_active_package_binding(
                routine_id,
                version=authority.get("routine_version"),
                expected_digest=str(authority.get("package_digest") or ""),
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        except RoutineError as exc:
            if exc.code in {
                "package_review_required",
                "routine_version_not_installed",
                "routine_version_binding_invalid",
            }:
                return await self._block_parent_for_recovery_prerequisite(
                    job,
                    reason_code=exc.code,
                )
            raise
        current = await self._claim_parent_for_recovery(job, owner_principal_id=owner_principal_id, owner_session_id=owner_session_id)
        watch_checkpoint = (
            _job_checkpoint(current, "routine:watch_child_blocked")
            or _job_checkpoint(current, "routine:watch_readback_verified")
            or _job_checkpoint(current, "routine:watch_child_recorded")
        )
        publication_checkpoint = _job_checkpoint(current, "routine:publication_child_recorded")
        if not publication_checkpoint:
            # The child adoption checkpoint is written immediately before M3
            # prepare.  A crash after M3 creates its approval job but before
            # the later parent checkpoint must still be recoverable by the
            # deterministic invocation/child identity.
            invocation_uuid = str(authority.get("invocation_uuid") or "")
            if invocation_uuid:
                try:
                    operation_uuid = str(
                        uuid.uuid5(uuid.UUID(invocation_uuid), "seraph:guardian-routine:publication")
                    )
                    expected_m3_job_id = _expected_publication_job_id(owner_principal_id, operation_uuid)
                    publication_child_id = _child_job_id(invocation_uuid, "publication")
                except (AttributeError, TypeError, ValueError) as exc:
                    raise RoutineError("routine_invocation_binding_missing") from exc
                child = await _r.durable_job_repository.get_job(publication_child_id)
                child_checkpoint = _publication_binding_checkpoint(child)
                if child_checkpoint:
                    m3_job_id = str(child_checkpoint.get("m3_job_id") or "")
                    if not m3_job_id:
                        raise RoutineError("routine_publication_provenance_missing")
                    if m3_job_id != expected_m3_job_id:
                        latest = await _r.durable_job_repository.get_job(job_id) or current
                        if latest.get("status") == "running":
                            lease = latest.get("lease") or {}
                            try:
                                await _r.durable_job_repository.transition_job(
                                    job_id,
                                    "blocked",
                                    owner=lease.get("owner"),
                                    fencing_token=lease.get("fencing_token"),
                                    expected_revision=latest.get("revision"),
                                    reason="routine_publication_binding_conflict",
                                    result={
                                        "learning": "no_learning",
                                        "publication_child_job_id": publication_child_id,
                                        "m3_job_id": m3_job_id,
                                        "operator_action": "reconcile_or_cancel",
                                    },
                                    result_summary="persisted publication child binding does not match its deterministic M3 identity",
                                )
                            except Exception:
                                pass
                        return {
                            "status": "blocked",
                            "job_id": job_id,
                            "child_job_id": publication_child_id,
                            "m3_job_id": m3_job_id,
                            "reason_code": "routine_publication_binding_conflict",
                            "recovery": "reconcile_or_cancel",
                            "operator_action": "reconcile_or_cancel",
                            "learning": "no_learning",
                            "operator_visible": True,
                        }
                    m3_job = await _r.durable_job_repository.get_job(m3_job_id)
                    if not m3_job:
                        return await self._cancel_stale_child(
                            child or {},
                            parent=current,
                            step_id="github_followthrough",
                            reason_code="routine_publication_child_missing",
                            operator_action="restart_routine_invocation",
                            cancel_external=False,
                        )
                    publication_checkpoint = {
                        **dict(child_checkpoint),
                        "child_job_id": publication_child_id,
                    }
                    try:
                        current, child = await self._persist_adopted_publication_checkpoints(
                            current,
                            child or {},
                            publication_child_id=publication_child_id,
                            m3_job_id=m3_job_id,
                            m3_job=m3_job,
                        )
                    except Exception as exc:
                        reason_code = (
                            exc.code if isinstance(exc, RoutineError) else "routine_publication_adoption_failed"
                        )
                        return await self._block_parent_for_publication_adoption(
                            current,
                            reason_code=reason_code,
                            child_job_id=publication_child_id,
                            m3_job_id=m3_job_id,
                        )
        if publication_checkpoint:
            m3_job_id = str(publication_checkpoint.get("m3_job_id") or "")
            if not m3_job_id:
                raise RoutineError("routine_publication_provenance_missing")
            publication_child_id = str(publication_checkpoint.get("child_job_id") or "")
            publication_child = (
                await _r.durable_job_repository.get_job(publication_child_id)
                if publication_child_id
                else None
            )
            m3_job = await _r.durable_job_repository.get_job(m3_job_id)
            if not m3_job:
                raise RoutineError("routine_publication_child_missing")
            parent_lease = _as_mapping(current.get("lease"))
            if (
                publication_child
                and publication_child.get("status") in {
                    "accepted",
                    "queued",
                    "running",
                    "awaiting_approval",
                    "blocked",
                }
                and int(publication_child.get("parent_fencing_token") or 0)
                != int(parent_lease.get("fencing_token") or 0)
            ):
                if m3_job.get("status") not in {"awaiting_approval", "queued"}:
                    return await self._cancel_stale_child(
                        publication_child,
                        parent=current,
                        step_id="github_followthrough",
                    )
                try:
                    current, publication_child = await self._persist_adopted_publication_checkpoints(
                        current,
                        publication_child,
                        publication_child_id=publication_child_id,
                        m3_job_id=m3_job_id,
                        m3_job=m3_job,
                    )
                except Exception as exc:
                    reason_code = (
                        exc.code if isinstance(exc, RoutineError) else "routine_publication_adoption_failed"
                    )
                    return await self._block_parent_for_publication_adoption(
                        current,
                        reason_code=reason_code,
                        child_job_id=publication_child_id,
                        m3_job_id=m3_job_id,
                    )
                parent_lease = _as_mapping(current.get("lease"))
            if m3_job.get("status") in {"awaiting_approval", "queued", "running"}:
                try:
                    from src.extensions.github_consent import require_followthrough_consent
                    write_authority = m3_job.get("declared_authority") or {}
                    await require_followthrough_consent(principal=owner_principal_id, root=owner_session_id,
                        action=write_authority.get("action"), repository=write_authority.get("repository"),
                        revision=write_authority.get("connection_revision"), binding=write_authority.get("github_consent"))
                    github_consent_current = True
                except Exception:
                    github_consent_current = False
                if not github_consent_current:
                    latest = await _r.durable_job_repository.get_job(job_id) or current
                    if latest.get("status") == "running":
                        lease = latest.get("lease") or {}
                        await _r.durable_job_repository.transition_job(
                            job_id,
                            "blocked",
                            owner=lease.get("owner"),
                            fencing_token=lease.get("fencing_token"),
                            expected_revision=latest.get("revision"),
                            reason="external_mutation_grant_required",
                            result={"learning": "no_learning", "m3_job_id": m3_job_id},
                            result_summary="publication recovery requires current external-mutation authority",
                        )
                    return {
                        "status": "blocked",
                        "job_id": job_id,
                        "m3_job_id": m3_job_id,
                        "reason_code": "external_mutation_grant_required",
                        "learning": "no_learning",
                        "operator_visible": True,
                    }
                # Recovery may sit blocked while an operator reviews the
                # publication. Re-read the routine and the parent lease at the
                # final handoff point so a pause, revoke, or lease takeover
                # cannot dispatch M3 under stale authority.
                fresh_parent = await _r.durable_job_repository.get_job(job_id) or current
                raw_fresh_authority = fresh_parent.get("declared_authority")
                fresh_authority: Mapping[str, Any] = raw_fresh_authority if isinstance(raw_fresh_authority, Mapping) else authority
                await self._require_active_routine(
                    routine_id,
                    owner_principal_id=owner_principal_id,
                    owner_session_id=owner_session_id,
                    expected_revision=int(fresh_authority.get("routine_revision") or routine.revision),
                )
                claimed_lease = _as_mapping(current.get("lease"))
                fresh_lease = _as_mapping(fresh_parent.get("lease"))
                if (
                    fresh_parent.get("status") != "running"
                    or int(fresh_lease.get("fencing_token") or 0) != int(claimed_lease.get("fencing_token") or 0)
                ):
                    return {
                        "status": fresh_parent.get("status") or "blocked",
                        "job_id": job_id,
                        "m3_job_id": m3_job_id,
                        "reason_code": "routine_recovery_fence_stale",
                        "recovery": "reconcile",
                        "learning": "no_learning",
                        "operator_visible": True,
                    }
                current = fresh_parent
                try:
                    await self._require_active_package_binding(
                        routine_id,
                        version=fresh_authority.get("routine_version"),
                        expected_digest=str(fresh_authority.get("package_digest") or ""),
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                    )
                except RoutineError as exc:
                    if exc.code not in {
                        "package_review_required",
                        "routine_version_not_installed",
                        "routine_version_binding_invalid",
                    }:
                        raise
                    return await self._block_parent_for_recovery_prerequisite(
                        current,
                        reason_code=exc.code,
                    )
                m3_result = await _r.GitHubFollowthroughService().execute(
                    owner_principal_id=owner_principal_id,
                    job_id=m3_job_id,
                    owner_session_id=owner_session_id,
                    external_mutation_granted=external_mutation_granted,
                )
                m3_job = await _r.durable_job_repository.get_job(m3_job_id) or m3_job
            else:
                m3_result = m3_job
            reacquired = await self._reacquire_parent_after_child(
                current,
                routine_id=routine_id,
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
            if reacquired is None:
                latest = await _r.durable_job_repository.get_job(job_id) or current
                return {
                    "status": "blocked",
                    "job_id": job_id,
                    "m3_job_id": m3_job_id,
                    "child": m3_result,
                    "reason_code": "routine_recovery_fence_stale",
                    "recovery": "reconcile",
                    "learning": "no_learning",
                    "operator_visible": True,
                    "parent_status": latest.get("status") or "blocked",
                }
            current = reacquired
            if m3_job.get("status") == "succeeded" and _r._verified_readback(m3_job):
                done = await self._finalize_parent(
                    current,
                    result={"publication_child_job_id": publication_checkpoint.get("child_job_id"), "m3_job_id": m3_job_id, "status": "succeeded", "remote_id": m3_result.get("remote_id"), "browser_url": m3_result.get("remote_url")},
                    reason="publication_readback_verified",
                )
                return {"status": "succeeded", "job_id": job_id, "child": m3_result, "learning": "no_learning", "durable": done}
            child_status = str(m3_job.get("status") or m3_result.get("status") or "blocked")
            if child_status in {"unknown_external_effect", "blocked"}:
                lease = current.get("lease") or {}
                await _r.durable_job_repository.transition_job(
                    job_id,
                    "blocked",
                    owner=lease.get("owner"),
                    fencing_token=lease.get("fencing_token"),
                    expected_revision=current.get("revision"),
                    reason="publication_requires_reconciliation",
                    result={
                        "learning": "no_learning",
                        "m3_job_id": m3_job_id,
                        "child_status": child_status,
                        "operator_action": "reconcile_or_cancel",
                    },
                    result_summary="publication child is blocked or has an unknown external effect; reconcile before retry or cancel",
                )
                return {
                    "status": "blocked",
                    "job_id": job_id,
                    "m3_job_id": m3_job_id,
                    "child_status": child_status,
                    "child": m3_result,
                    "reason_code": "publication_requires_reconciliation",
                    "recovery": "reconcile_or_cancel",
                    "operator_action": "reconcile_or_cancel",
                    "learning": "no_learning",
                    "operator_visible": True,
                }
            lease = current.get("lease") or {}
            await _r.durable_job_repository.transition_job(
                job_id,
                "blocked",
                owner=lease.get("owner"),
                fencing_token=lease.get("fencing_token"),
                expected_revision=current.get("revision"),
                reason="awaiting_publication_approval",
                result={"learning": "no_learning", "m3_job_id": m3_job_id, "child_status": child_status},
                result_summary="publication remains pending or requires reconciliation",
            )
            return {"status": "awaiting_publication_approval", "job_id": job_id, "m3_job_id": m3_job_id, "child": m3_result, "learning": "no_learning"}
        if watch_checkpoint:
            m1_job_id = str(watch_checkpoint.get("m1_job_id") or "")
            packet_id = str(watch_checkpoint.get("packet_id") or "")
            watch_child_id = str(watch_checkpoint.get("child_job_id") or "")
            if not watch_child_id:
                invocation_uuid = str(authority.get("invocation_uuid") or "")
                if invocation_uuid:
                    watch_child_id = _child_job_id(invocation_uuid, "watch")
            if not m1_job_id and watch_child_id:
                watch_id = str(
                    watch_checkpoint.get("watch_id")
                    or authority.get("source_watch_id")
                    or ""
                )
                if watch_id:
                    m1_job_id = f"source-watch:{watch_id}:{watch_child_id}"
            if not packet_id:
                # ``watch_child_recorded`` is written before M1 dispatch. A
                # crash at this boundary has no parent-owned readback yet.
                # Close the deterministic M1 reservation (if one exists),
                # cancel the wrapper, and leave a visible operator recovery
                # receipt instead of returning with the parent still running.
                watch_child = (
                    await _r.durable_job_repository.get_job(watch_child_id)
                    if watch_child_id
                    else None
                )
                if watch_child:
                    cancellation = await self._cancel_stale_child(
                        watch_child,
                        parent=current,
                        step_id="guardian_watch_run",
                        reason_code="routine_watch_outcome_checkpoint_missing",
                        operator_action="recover_or_cancel",
                    )
                    return {
                        **cancellation,
                        "status": "blocked",
                        "job_id": job_id,
                        "child_job_id": watch_child_id,
                        "m1_job_id": m1_job_id or None,
                        "reason_code": cancellation.get("reason_code")
                        or "routine_watch_outcome_checkpoint_missing",
                        "recovery": cancellation.get("recovery") or "recover_or_cancel",
                        "operator_action": cancellation.get("operator_action") or "recover_or_cancel",
                        "operator_visible": True,
                        "learning": "no_learning",
                    }
                latest = await _r.durable_job_repository.get_job(job_id) or current
                if latest.get("status") == "running":
                    lease = _as_mapping(latest.get("lease"))
                    await _r.durable_job_repository.transition_job(
                        job_id,
                        "blocked",
                        owner=str(lease.get("owner") or ""),
                        fencing_token=int(lease.get("fencing_token") or 0),
                        expected_revision=latest.get("revision"),
                        reason="routine_watch_outcome_checkpoint_missing",
                        result={
                            "learning": "no_learning",
                            "child_job_id": watch_child_id,
                            "m1_job_id": m1_job_id or None,
                            "operator_action": "recover_or_cancel",
                        },
                        result_summary="source-watch child outcome is missing and requires operator recovery",
                    )
                return {
                    "status": "blocked",
                    "job_id": job_id,
                    "child_job_id": watch_child_id,
                    "m1_job_id": m1_job_id or None,
                    "reason_code": "routine_watch_outcome_checkpoint_missing",
                    "recovery": "recover_or_cancel",
                    "operator_action": "recover_or_cancel",
                    "operator_visible": True,
                    "learning": "no_learning",
                }
            if m1_job_id and packet_id:
                watch_child = (
                    await _r.durable_job_repository.get_job(watch_child_id)
                    if watch_child_id
                    else None
                )
                parent_lease = _as_mapping(current.get("lease"))
                if (
                    watch_child
                    and watch_child.get("status") in {
                        "accepted",
                        "queued",
                        "running",
                        "awaiting_approval",
                        "blocked",
                    }
                    and int(watch_child.get("parent_fencing_token") or 0)
                    != int(parent_lease.get("fencing_token") or 0)
                ):
                    return await self._cancel_stale_child(
                        watch_child,
                        parent=current,
                        step_id="guardian_watch_run",
                    )
                m1_job = await _r.durable_job_repository.get_job(m1_job_id)
                if m1_job and m1_job.get("status") == "awaiting_approval":
                    approval_id = str(watch_checkpoint.get("approval_id") or (m1_job.get("declared_authority") or {}).get("approval_id") or "")
                    approval = await _r.approval_repository.get(approval_id)
                    if approval and approval.status == "approved":
                        async with db_engine.get_session() as db:
                            packet = (await db.execute(select(GuardianDecisionPacket).where(GuardianDecisionPacket.id == packet_id))).scalars().first()
                            if packet is None:
                                raise RoutineError("routine_watch_packet_not_found")
                            packet_digest = _sha(packet.proposal_text + packet.task_text)
                            watch_id = packet.source_watch_id
                            plan_revision = int(packet.plan_revision)
                            db.expunge(packet)
                        await _r.source_watch_service.execute_packet(
                            watch_id=watch_id,
                            packet_id=packet_id,
                            expected_packet_digest=packet_digest,
                            approval_id=approval_id,
                            expected_approval_revision=m1_job.get("revision"),
                            owner_principal_id=owner_principal_id,
                            owner_session_id=owner_session_id,
                        )
                        m1_job = await _r.durable_job_repository.get_job(m1_job_id) or m1_job
                        watch_checkpoint = {**watch_checkpoint, "status": "succeeded"}
                if m1_job and m1_job.get("status") == "succeeded" and _r._verified_readback(m1_job):
                    reacquired = await self._reacquire_parent_after_child(
                        current,
                        routine_id=routine_id,
                        owner_principal_id=owner_principal_id,
                        owner_session_id=owner_session_id,
                    )
                    if reacquired is None:
                        latest = await _r.durable_job_repository.get_job(job_id) or current
                        return {
                            "status": "blocked",
                            "job_id": job_id,
                            "child_job_id": watch_child_id,
                            "packet_id": packet_id,
                            "reason_code": "routine_recovery_fence_stale",
                            "recovery": "reconcile",
                            "learning": "no_learning",
                            "operator_visible": True,
                            "parent_status": latest.get("status") or "blocked",
                        }
                    current = reacquired
                    latest = current
                    lease = latest.get("lease") or {}
                    updated = await _r.durable_job_repository.record_checkpoint(
                        job_id,
                        checkpoint_id="routine:watch_readback_verified",
                        state={"step_id": "guardian_watch_run", "child_job_id": watch_child_id, "status": "succeeded"},
                        checkpoint_payload={**watch_checkpoint, "status": "succeeded", "m1_job_id": m1_job_id, "packet_id": packet_id},
                        safe=True,
                        owner=str(lease.get("owner") or ""),
                        fencing_token=int(lease.get("fencing_token") or 0),
                        expected_revision=latest.get("revision"),
                    )
                    latest = await _r.durable_job_repository.get_job(job_id) or updated
                    lease = latest.get("lease") or {}
                    await _r.durable_job_repository.transition_job(job_id, "blocked", owner=lease.get("owner"), fencing_token=lease.get("fencing_token"), expected_revision=latest.get("revision"), reason="awaiting_publication_preview", result={"learning": "no_learning", "watch_child_job_id": watch_child_id, "m1_job_id": m1_job_id, "packet_id": packet_id}, result_summary="fresh M3 publication preview is required")
                    return {"status": "awaiting_publication_preview", "job_id": job_id, "child_job_id": watch_child_id, "packet_id": packet_id, "learning": "no_learning"}
            latest = await _r.durable_job_repository.get_job(job_id) or current
            if latest.get("status") == "running":
                lease = latest.get("lease") or {}
                await _r.durable_job_repository.transition_job(job_id, "blocked", owner=lease.get("owner"), fencing_token=lease.get("fencing_token"), expected_revision=latest.get("revision"), reason="awaiting_child_approval", result={"learning": "no_learning", "watch_child_job_id": watch_child_id}, result_summary="the persisted M1 child still requires approval or recovery")
            return {"status": "awaiting_child_approval", "job_id": job_id, "child_job_id": watch_child_id, "learning": "no_learning"}
        return {"status": current.get("status"), "job_id": job_id, "recovery": "no_child_checkpoint", "operator_visible": True}

    async def pause_or_revoke(self: _RoutineSelf, routine_id: str, *, state: str, expected_revision: int, reason: str, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
        if state not in {"paused", "revoked"}:
            raise RoutineError("routine_state_invalid", status_code=422)
        routine = await self._routine(routine_id, owner_principal_id)
        if routine.revision != expected_revision:
            raise RoutineError("routine_revision_stale")
        if str(routine.owner_session_id or "") != str(owner_session_id or ""):
            raise RoutineError("routine_owner_session_mismatch", status_code=403)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        # Flip the canonical routine state first. Child admission and child
        # execution both re-read this CAS-bound revision, so a pause/revoke
        # cannot race a new child into an effect after the operator request.
        async with db_engine.get_session() as db:
            result = await db.execute(update(GuardianRoutine).where(col(GuardianRoutine.id) == routine_id, col(GuardianRoutine.owner_principal_id) == owner_principal_id, col(GuardianRoutine.owner_session_id) == owner_session_id, col(GuardianRoutine.revision) == expected_revision, col(GuardianRoutine.state) != "revoked").values(state=state, revision=GuardianRoutine.revision + 1, updated_at=_now()))
            if cast(CursorResult[Any], result).rowcount != 1:
                raise RoutineError("routine_revision_stale")
        cancellation_failures = await self._cancel_pending_jobs(
            routine_id,
            reason=f"routine_{state}:{reason}",
            owner_principal_id=owner_principal_id,
            owner_session_id=owner_session_id,
        )
        if cancellation_failures:
            return {
                "status": "blocked",
                "routine_state": state,
                "routine_id": routine_id,
                "reason": reason,
                "reason_code": "routine_child_cancellation_incomplete",
                "recovery": "reconcile_or_cancel",
                "operator_action": "reconcile_or_cancel",
                "blocked_jobs": cancellation_failures,
                "operator_visible": True,
            }
        return {"status": state, "routine_id": routine_id, "reason": reason}

    async def rollback(self: _RoutineSelf, routine_id: str, req: RoutineRollbackRequest, *, owner_principal_id: str, owner_session_id: str) -> dict[str, Any]:
        routine = await self._routine(routine_id, owner_principal_id)
        if routine.state == "revoked":
            raise RoutineError("routine_revoked_terminal")
        prior_state = str(routine.state or "")
        if str(routine.owner_session_id or "") != str(owner_session_id or ""):
            raise RoutineError("routine_owner_session_mismatch", status_code=403)
        version = await self._version(routine_id, req.target_version)
        if routine.revision != req.expected_routine_revision or not version.installed_package_digest:
            raise RoutineError("routine_revision_or_version_invalid")
        package = self._package_readback(
            owner_principal_id,
            owner_session_id,
            routine_id,
            int(req.target_version),
            version.installed_package_digest,
        )
        if package.get("status") != "active" or package.get("digest") != version.installed_package_digest:
            raise RoutineError("package_review_required")
        # Quarantine the selector before touching any child job.  A rollback
        # must never make a routine active while an old invocation still owns
        # an unresolved cancellation.  Keep the target version unselected
        # until every cancellation has a durable success receipt.
        async with db_engine.get_session() as db:
            result = await db.execute(
                update(GuardianRoutine)
                .where(
                    col(GuardianRoutine.id) == routine_id,
                    col(GuardianRoutine.owner_principal_id) == owner_principal_id,
                    col(GuardianRoutine.owner_session_id) == owner_session_id,
                    col(GuardianRoutine.revision) == req.expected_routine_revision,
                    col(GuardianRoutine.state) != "revoked",
                )
                .values(
                    state="paused",
                    revision=GuardianRoutine.revision + 1,
                    updated_at=_now(),
                )
            )
            if cast(CursorResult[Any], result).rowcount != 1:
                raise RoutineError("routine_revision_stale")
        try:
            cancellation_failures = await self._cancel_pending_jobs(
                routine_id,
                reason=f"routine_rollback:{req.reason}",
                owner_principal_id=owner_principal_id,
                owner_session_id=owner_session_id,
            )
        except Exception as exc:
            # The quarantine update above is the safety boundary.  If the
            # cancellation enumerator itself fails, retain paused state and
            # expose an operator recovery receipt instead of reactivating.
            cancellation_failures = [
                {
                    "job_id": None,
                    "status": "blocked",
                    "reason_code": type(exc).__name__,
                    "operator_action": "reconcile_or_cancel",
                }
            ]
        if cancellation_failures:
            return {
                "status": "blocked",
                "routine_state": "paused",
                "routine_id": routine_id,
                "reason_code": "routine_child_cancellation_incomplete",
                "recovery": "reconcile_or_cancel",
                "operator_action": "reconcile_or_cancel",
                "blocked_jobs": cancellation_failures,
                "operator_visible": True,
            }
        # Only a successful cancellation pass may select the target version.
        # Preserve the operator's prior lifecycle state: a paused routine
        # remains paused after selecting a different version and can only be
        # resumed by the explicit routine resume path.
        async with db_engine.get_session() as db:
            result = await db.execute(
                update(GuardianRoutine)
                .where(
                    col(GuardianRoutine.id) == routine_id,
                    col(GuardianRoutine.owner_principal_id) == owner_principal_id,
                    col(GuardianRoutine.owner_session_id) == owner_session_id,
                    col(GuardianRoutine.revision) == int(req.expected_routine_revision) + 1,
                    col(GuardianRoutine.state) == "paused",
                    col(GuardianRoutine.state) != "revoked",
                )
                .values(
                    state=prior_state,
                    current_version=req.target_version,
                    revision=GuardianRoutine.revision + 1,
                    updated_at=_now(),
                )
            )
            if cast(CursorResult[Any], result).rowcount != 1:
                raise RoutineError("routine_revision_stale")
        return await self.read(routine_id, owner_principal_id=owner_principal_id, owner_session_id=owner_session_id)
